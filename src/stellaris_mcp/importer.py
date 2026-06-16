from __future__ import annotations

import enum
import gzip
import json
import os
import sqlite3
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlparse

from bs4 import BeautifulSoup

from stellaris_mcp.config import CANONICAL_ROOT, DOMAIN
from stellaris_mcp.storage import SCHEMA


@dataclass(frozen=True)
class Thresholds:
    max_warned_ratio: float = 0.05
    max_fallback_ratio: float = 0.05
    min_pagecount_ratio: float = 0.9
    min_rawhtml_ratio: float = 0.5
    min_column_nonempty_ratio: float = 0.8
    min_cell_coverage_ratio: float = 0.9

    def __post_init__(self) -> None:
        for fname in (
            "max_warned_ratio",
            "max_fallback_ratio",
            "min_pagecount_ratio",
            "min_rawhtml_ratio",
            "min_column_nonempty_ratio",
            "min_cell_coverage_ratio",
        ):
            v = getattr(self, fname)
            if isinstance(v, bool) or not isinstance(v, (int, float)):
                raise ValueError(f"{fname} must be a float in [0.0, 1.0], got {v!r}")
            if not (0.0 <= v <= 1.0):
                raise ValueError(f"{fname} must be in [0.0, 1.0], got {v!r}")


DEFAULT_THRESHOLDS = Thresholds()


class FailureCode(enum.Enum):
    EMPTY_SOURCE = "EMPTY_SOURCE"
    PAGECOUNT_TOO_LOW = "PAGECOUNT_TOO_LOW"
    WARNED_RATIO_EXCEEDED = "WARNED_RATIO_EXCEEDED"
    FALLBACK_RATIO_EXCEEDED = "FALLBACK_RATIO_EXCEEDED"
    GOLDEN_PAGE_MISSING = "GOLDEN_PAGE_MISSING"
    GOLDEN_PAGE_STRUCTURE = "GOLDEN_PAGE_STRUCTURE"
    LEGACY_REQUIRES_OVERRIDE = "LEGACY_REQUIRES_OVERRIDE"


class PublishError(Exception):
    pass


class SourceUnreadable(PublishError):
    pass


class BackupFailed(PublishError):
    pass


class ImportFailed(PublishError):
    pass


class ReplaceFailed(PublishError):
    pass


EXCLUDED_NAMESPACES = frozenset(
    {
        "special", "talk", "user", "user_talk",
        "project", "project_talk", "file", "file_talk",
        "mediawiki", "mediawiki_talk", "template", "template_talk",
        "help", "help_talk", "category", "category_talk",
        "module", "module_talk", "property", "property_talk",
        "stellaris_wiki", "stellaris_wiki_talk",
    }
)
EXCLUDED_QUERY_KEYS = frozenset({"action", "oldid", "diff"})

_DATA_TABLE_CLASSES = frozenset({"wikitable", "mildtable"})


def page_namespace(url: str) -> str | None:
    """Return the lowercased MediaWiki namespace of a page URL, or None.

    Uses urlparse (no string `contains`). Handles /index.php?title=... and
    percent-encoded paths. The namespace is the prefix before the first ':'
    in the page name, after percent-decoding.
    """
    parts = urlparse(url)
    path = parts.path or ""
    if path.rsplit("/", 1)[-1].lower() == "index.php":
        qs = parse_qs(parts.query)
        name = qs.get("title", [""])[0]
    else:
        name = path.lstrip("/").split("/", 1)[0]
    name = unquote(name)
    if ":" in name:
        return name.split(":", 1)[0].lower()
    return None


def _has_excluded_query(url: str) -> bool:
    keys = {k.lower() for k in parse_qs(urlparse(url).query, keep_blank_values=True)}
    return bool(keys & EXCLUDED_QUERY_KEYS)


def is_qualifying(url: str, http_status: int | None) -> bool:
    """Return True if this page should be imported.

    Filters on http_status, namespace, and excluded query keys only.
    Empty content is no longer a disqualifier here — that becomes a per-page
    extraction concern handled in import_snapshot.
    """
    if http_status != 200:
        return False
    if page_namespace(url) in EXCLUDED_NAMESPACES:
        return False
    if _has_excluded_query(url):
        return False
    return True


def _read_only_uri(path: Path) -> str:
    return path.resolve().as_uri() + "?mode=ro"


def _is_data_table_bs(tag) -> bool:
    """Check if a BS4 tag is a data table (wikitable or mildtable)."""
    classes = set(tag.get("class", []))
    return bool(_DATA_TABLE_CLASSES & classes)


def _expected_table_stats(
    html: str,
    min_cell_coverage_ratio: float = DEFAULT_THRESHOLDS.min_cell_coverage_ratio,
) -> dict:
    """Independent lightweight integrity check of the raw HTML.

    Counts top-level data tables, their data rows, and non-empty cells using
    BeautifulSoup directly — NOT reusing wiki_extract logic.

    A top-level data table is one whose class intersects {wikitable, mildtable}
    AND which is NOT nested inside another such data table.

    Returns:
        table_count: number of top-level data tables
        total_data_rows: sum of data rows (rows with ≥1 <td>) across all top-level
            tables, excluding rows that belong to a nested table
        nonempty_cell_count: count of <td> in top-level tables (not nested) with
            non-empty visible text
    """
    soup = BeautifulSoup(html, "lxml")

    # Find all tables matching data-table classes
    all_data_tables = [t for t in soup.find_all("table") if _is_data_table_bs(t)]

    # Top-level = not nested inside another data table
    top_level = []
    for tbl in all_data_tables:
        parent = tbl.find_parent(lambda t: t is not tbl and t.name == "table" and _is_data_table_bs(t))
        if parent is None:
            top_level.append(tbl)

    total_data_rows = 0
    nonempty_cell_count = 0

    for tbl in top_level:
        # Only <tr> whose nearest ancestor table is this table
        for tr in tbl.find_all("tr"):
            if tr.find_parent("table") is not tbl:
                continue
            # Count <td> cells belonging to this tr (nearest ancestor tr is this tr)
            tds = [
                td for td in tr.find_all("td")
                if td.find_parent("tr") is tr and td.find_parent("table") is tbl
            ]
            if tds:
                total_data_rows += 1
                for td in tds:
                    text = td.get_text(" ").strip()
                    if text:
                        nonempty_cell_count += 1

    return {
        "table_count": len(top_level),
        "total_data_rows": total_data_rows,
        "nonempty_cell_count": nonempty_cell_count,
    }


def _extract_page(
    raw_html: bytes | None,
    source_content: str | None,
    min_cell_coverage_ratio: float = DEFAULT_THRESHOLDS.min_cell_coverage_ratio,
) -> tuple[str, str | None, int, str | None]:
    """Extract content and tables_json for a single page.

    Tries raw_html first (gzip → html → extract_wiki → integrity check).
    Falls back to source_content on any failure.

    Returns:
        (content, tables_json, fallback_reason_or_none, structural_warning_reason_or_none)
        - content: final text content (may be empty string, never None)
        - tables_json: JSON string or None
        - fallback_reason: non-None string if we fell back to source content
        - structural_warning: non-None string if integrity check flagged this page
    """
    from stellaris_mcp.wiki_extract import extract_wiki

    source_content = source_content or ""

    if raw_html is None:
        return source_content, None, "no_raw_html", None

    # Try gzip decode
    try:
        html = gzip.decompress(raw_html).decode("utf-8")
    except Exception:
        return source_content, None, "gzip_decode_failed", None

    # Try extraction
    try:
        result = extract_wiki(html)
    except Exception:
        return source_content, None, "extract_wiki_failed", None

    # Integrity check
    expected = _expected_table_stats(html, min_cell_coverage_ratio)
    output_table_count = len(result.tables)
    output_data_rows = sum(len(t["rows"]) for t in result.tables)
    output_nonempty_cells = sum(
        1
        for t in result.tables
        for row in t["rows"]
        for v in row["cells"].values()
        if v
    )

    structural_warning: str | None = None
    if expected["table_count"] > 0:
        if output_table_count < expected["table_count"]:
            structural_warning = (
                f"table count shortfall: expected {expected['table_count']}, "
                f"got {output_table_count}"
            )
        elif output_data_rows < expected["total_data_rows"]:
            structural_warning = (
                f"data row shortfall: expected {expected['total_data_rows']}, "
                f"got {output_data_rows}"
            )
        elif (
            expected["nonempty_cell_count"] > 0
            and output_nonempty_cells
            < expected["nonempty_cell_count"] * min_cell_coverage_ratio
        ):
            structural_warning = (
                f"cell coverage shortfall: expected "
                f"{expected['nonempty_cell_count'] * min_cell_coverage_ratio:.1f}, "
                f"got {output_nonempty_cells}"
            )

    if structural_warning is not None:
        # Fall back: use source content, tables_json=NULL
        return source_content, None, "structural_warning", structural_warning

    extracted_content = result.content
    tables_json = json.dumps(result.tables, ensure_ascii=False) if result.tables is not None else None

    # Use source content as ultimate fallback if extracted content is empty
    final_content = extracted_content if extracted_content.strip() else source_content

    return final_content, tables_json, None, None


def _has_column(conn: sqlite3.Connection, table: str, column: str) -> bool:
    return any(row[1] == column for row in conn.execute(f"PRAGMA table_info({table})"))


def import_snapshot(source_db: Path, target_db: Path) -> dict:
    """Filtered snapshot sync from web-search source DB into the local query DB.

    Re-extracts wiki tables from stored raw HTML (instead of copying web-search's
    mangled markdown content). Runs an independent integrity check. Returns rich
    metrics including fallback/warning stats.

    Keeps the existing stale-deletion semantics scoped to the canonical site.
    """
    source_db = Path(source_db)
    target_db = Path(target_db)

    src = sqlite3.connect(_read_only_uri(source_db), uri=True)
    src.row_factory = sqlite3.Row
    try:
        sites = src.execute(
            "SELECT id, last_crawled_at FROM sites WHERE root_url = ?",
            (CANONICAL_ROOT,),
        ).fetchall()
        if len(sites) == 0:
            raise LookupError(f"no source site with root_url={CANONICAL_ROOT!r}")
        if len(sites) > 1:
            raise LookupError(f"multiple source sites with root_url={CANONICAL_ROOT!r}")
        src_site_id = sites[0]["id"]
        last_crawled = sites[0]["last_crawled_at"]

        # Detect legacy source (no raw_html column)
        src_has_raw_html = _has_column(src, "pages", "raw_html")
        if src_has_raw_html:
            rows = src.execute(
                "SELECT url, title, content, http_status, fetched_at, raw_html "
                "FROM pages WHERE site_id = ?",
                (src_site_id,),
            ).fetchall()
        else:
            rows = src.execute(
                "SELECT url, title, content, http_status, fetched_at, NULL AS raw_html "
                "FROM pages WHERE site_id = ?",
                (src_site_id,),
            ).fetchall()
    finally:
        src.close()

    source_count = len(rows)

    # New is_qualifying: only filters on http_status + namespace + excluded query
    eligible = [r for r in rows if is_qualifying(r["url"], r["http_status"])]
    filtered_count = source_count - len(eligible)
    eligible_total = len(eligible)

    # Per-page extraction with fallback chain
    pages_to_write: list[dict] = []
    fallback_count = 0
    structural_warnings: list[dict] = []
    warned_pages = 0
    structured_count = 0
    rawhtml_with_data = 0

    for r in eligible:
        raw_html: bytes | None = r["raw_html"]
        if raw_html is not None:
            rawhtml_with_data += 1

        content, tables_json, fallback_reason, structural_warning = _extract_page(
            raw_html, r["content"]
        )

        if fallback_reason is not None:
            fallback_count += 1
        if structural_warning is not None:
            warned_pages += 1
            structural_warnings.append({"url": r["url"], "reason": structural_warning})
        if tables_json is not None:
            structured_count += 1

        pages_to_write.append(
            {
                "url": r["url"],
                "title": r["title"],
                "content": content,
                "http_status": r["http_status"],
                "fetched_at": r["fetched_at"],
                "tables_json": tables_json,
            }
        )

    eligible_urls = {p["url"] for p in pages_to_write}
    rawhtml_ratio = rawhtml_with_data / eligible_total if eligible_total > 0 else 0.0

    # Write to target
    target_db.parent.mkdir(parents=True, exist_ok=True)
    tgt = sqlite3.connect(target_db)
    tgt.row_factory = sqlite3.Row
    try:
        tgt.executescript(SCHEMA)
        # Migration: add tables_json if missing
        if not _has_column(tgt, "pages", "tables_json"):
            tgt.execute("ALTER TABLE pages ADD COLUMN tables_json TEXT")

        with tgt:  # single transaction
            tgt.execute(
                "INSERT INTO sites(root_url, domain, last_crawled_at) VALUES (?,?,?) "
                "ON CONFLICT(root_url) DO UPDATE SET last_crawled_at = excluded.last_crawled_at",
                (CANONICAL_ROOT, DOMAIN, last_crawled),
            )
            tgt_site_id = tgt.execute(
                "SELECT id FROM sites WHERE root_url = ?", (CANONICAL_ROOT,)
            ).fetchone()["id"]

            existing = {
                row["url"]
                for row in tgt.execute(
                    "SELECT url FROM pages WHERE site_id = ?", (tgt_site_id,)
                )
            }
            stale = existing - eligible_urls
            for url in stale:
                tgt.execute(
                    "DELETE FROM pages WHERE site_id = ? AND url = ?",
                    (tgt_site_id, url),
                )

            for p in pages_to_write:
                tgt.execute(
                    "INSERT INTO pages(site_id, url, title, content, http_status, fetched_at, tables_json) "
                    "VALUES (?,?,?,?,?,?,?) "
                    "ON CONFLICT(site_id, url) DO UPDATE SET "
                    "  title=excluded.title, content=excluded.content, "
                    "  http_status=excluded.http_status, fetched_at=excluded.fetched_at, "
                    "  tables_json=excluded.tables_json",
                    (
                        tgt_site_id,
                        p["url"],
                        p["title"],
                        p["content"],
                        p["http_status"],
                        p["fetched_at"],
                        p["tables_json"],
                    ),
                )
    finally:
        tgt.close()

    return {
        "source_count": source_count,
        "filtered_count": filtered_count,
        "imported_count": len(pages_to_write),
        "deleted_count": len(stale),
        "eligible_total": eligible_total,
        "fallback_count": fallback_count,
        "structural_warnings": structural_warnings,
        "warned_pages": warned_pages,
        "rawhtml_ratio": rawhtml_ratio,
        "structured_count": structured_count,
    }


# ---------------------------------------------------------------------------
# publish_snapshot — new types
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Failure:
    code: FailureCode
    detail: str


@dataclass
class PublishResult:
    replaced: bool
    mode: str
    metrics: dict
    failures: list[Failure] = field(default_factory=list)


# ---------------------------------------------------------------------------
# publish_snapshot — private helpers
# ---------------------------------------------------------------------------


def _sqlite_backup(src_path: Path, dst_path: Path) -> None:
    """Copy src SQLite DB to dst via the Online Backup API (consistent snapshot)."""
    src_conn = sqlite3.connect(src_path)
    dst_conn = sqlite3.connect(dst_path)
    try:
        src_conn.backup(dst_conn)
    finally:
        dst_conn.close()
        src_conn.close()


def _count_canonical_pages(db_path: Path) -> int:
    """Count canonical-site pages in *db_path*.  Returns 0 if the DB doesn't exist."""
    if not db_path.exists():
        return 0
    conn = sqlite3.connect(db_path)
    try:
        row = conn.execute(
            "SELECT COUNT(*) FROM pages p "
            "JOIN sites s ON s.id = p.site_id "
            "WHERE s.root_url = ?",
            (CANONICAL_ROOT,),
        ).fetchone()
        return int(row[0]) if row else 0
    except sqlite3.DatabaseError:
        return 0
    finally:
        conn.close()


def _apply_aliases(columns: list[str], aliases: dict[str, str]) -> list[str]:
    return [aliases.get(col, col) for col in columns]


def _run_golden_gate(
    staging: Path,
    thresholds: Thresholds,
) -> list[Failure]:
    """Check golden pages in staging DB.  Returns a (possibly empty) list of Failure."""
    from stellaris_mcp.golden import GOLDEN_PAGES
    from stellaris_mcp.storage import ReadOnlyStore

    failures: list[Failure] = []
    store = ReadOnlyStore(staging)

    for page in GOLDEN_PAGES:
        res = store.get_page(page.url)
        if res["match"] not in {"url", "title"}:
            failures.append(Failure(FailureCode.GOLDEN_PAGE_MISSING, page.url))
            continue

        tables: list[dict] = res["tables"]

        # Find main table: first table whose alias-mapped columns ⊇ required_columns
        main_table: dict | None = None
        for tbl in tables:
            mapped = set(_apply_aliases(tbl["columns"], page.column_aliases))
            if page.required_columns.issubset(mapped):
                main_table = tbl
                break

        if main_table is None:
            failures.append(
                Failure(
                    FailureCode.GOLDEN_PAGE_STRUCTURE,
                    f"{page.url}: no table with required columns {page.required_columns}",
                )
            )
            continue

        # Check key_columns non-empty ratio
        mapped_cols = _apply_aliases(main_table["columns"], page.column_aliases)
        rows = main_table["rows"]
        total_rows = len(rows)

        for key_col in page.key_columns:
            if key_col not in mapped_cols:
                failures.append(
                    Failure(
                        FailureCode.GOLDEN_PAGE_STRUCTURE,
                        f"{page.url}: key column {key_col!r} not found in mapped columns",
                    )
                )
                continue

            mapped_idx = mapped_cols.index(key_col)
            orig_col = main_table["columns"][mapped_idx]

            if total_rows == 0:
                ratio = 0.0
            else:
                nonempty = sum(
                    1
                    for row in rows
                    if str(row["cells"].get(orig_col, "")).strip()
                )
                ratio = nonempty / total_rows

            if ratio < thresholds.min_column_nonempty_ratio:
                failures.append(
                    Failure(
                        FailureCode.GOLDEN_PAGE_STRUCTURE,
                        (
                            f"{page.url}: column {key_col!r} non-empty ratio "
                            f"{ratio:.3f} < floor {thresholds.min_column_nonempty_ratio}"
                        ),
                    )
                )

    return failures


# ---------------------------------------------------------------------------
# publish_snapshot — public API
# ---------------------------------------------------------------------------


def publish_snapshot(
    source_db: Path,
    target_db: Path,
    *,
    allow_legacy: bool = False,
    thresholds: Thresholds = DEFAULT_THRESHOLDS,
) -> PublishResult:
    """Safely replace the live query DB only after staging passes all acceptance gates.

    Validation failures → return PublishResult(replaced=False) without touching live target.
    Operational failures (I/O, import) → raise typed PublishError subclass.
    """
    source_db = Path(source_db)
    target_db = Path(target_db)

    # ── Step 1: sidecar fail-closed ──────────────────────────────────────────
    if target_db.exists():
        for suffix in ("-wal", "-shm"):
            sidecar = Path(str(target_db) + suffix)
            if sidecar.exists():
                raise ReplaceFailed(
                    f"Live WAL sidecar detected ({sidecar}); "
                    "refusing to touch DB while an unexpected writer may be active."
                )

    # ── Step 2: create staging ───────────────────────────────────────────────
    target_db.parent.mkdir(parents=True, exist_ok=True)
    fd, staging_str = tempfile.mkstemp(
        dir=target_db.parent, suffix=".staging"
    )
    staging = Path(staging_str)
    os.close(fd)

    try:
        if target_db.exists():
            # Consistent snapshot via SQLite Online Backup API
            try:
                _sqlite_backup(target_db, staging)
            except Exception as exc:
                raise BackupFailed(f"SQLite backup failed: {exc}") from exc

        # ── Step 3: read live canonical page count (before import) ───────────
        live_canonical = _count_canonical_pages(target_db)

        # ── Step 4: import ───────────────────────────────────────────────────
        try:
            metrics = import_snapshot(source_db, staging)
        except LookupError as exc:
            raise SourceUnreadable(str(exc)) from exc
        except Exception as exc:
            raise ImportFailed(str(exc)) from exc

        # ── Step 6: mode detection (before the empty guard, so the reported
        # mode never contradicts rawhtml_ratio — 0.0 reads as legacy) ─────────
        eligible_total: int = metrics["eligible_total"]
        rawhtml_ratio: float = metrics["rawhtml_ratio"]
        mode = "structured" if rawhtml_ratio >= thresholds.min_rawhtml_ratio else "legacy"

        # ── Step 5: zero-denominator guard ───────────────────────────────────
        if eligible_total == 0:
            return PublishResult(
                replaced=False,
                mode=mode,
                metrics=metrics,
                failures=[Failure(FailureCode.EMPTY_SOURCE, "eligible_total == 0")],
            )

        if mode == "legacy" and not allow_legacy:
            return PublishResult(
                replaced=False,
                mode="legacy",
                metrics=metrics,
                failures=[
                    Failure(
                        FailureCode.LEGACY_REQUIRES_OVERRIDE,
                        f"rawhtml_ratio={rawhtml_ratio:.3f} < min_rawhtml_ratio="
                        f"{thresholds.min_rawhtml_ratio}; pass allow_legacy=True to override",
                    )
                ],
            )

        # ── Step 7: collect all gate failures ────────────────────────────────
        failures: list[Failure] = []

        # Pagecount gate (all modes, only if live target existed)
        if live_canonical > 0:
            staging_canonical = _count_canonical_pages(staging)
            min_required = thresholds.min_pagecount_ratio * live_canonical
            if staging_canonical < min_required:
                failures.append(
                    Failure(
                        FailureCode.PAGECOUNT_TOO_LOW,
                        (
                            f"staging has {staging_canonical} canonical pages, "
                            f"need >= {min_required:.1f} "
                            f"(live={live_canonical}, ratio={thresholds.min_pagecount_ratio})"
                        ),
                    )
                )

        # Structured-mode gates
        if mode == "structured":
            warned_ratio = metrics["warned_pages"] / eligible_total
            if warned_ratio > thresholds.max_warned_ratio:
                failures.append(
                    Failure(
                        FailureCode.WARNED_RATIO_EXCEEDED,
                        f"warned_ratio={warned_ratio:.3f} > max={thresholds.max_warned_ratio}",
                    )
                )

            fallback_ratio = metrics["fallback_count"] / eligible_total
            if fallback_ratio > thresholds.max_fallback_ratio:
                failures.append(
                    Failure(
                        FailureCode.FALLBACK_RATIO_EXCEEDED,
                        f"fallback_ratio={fallback_ratio:.3f} > max={thresholds.max_fallback_ratio}",
                    )
                )

            # Golden runtime gate
            failures.extend(_run_golden_gate(staging, thresholds))

        # ── Step 8: decide ───────────────────────────────────────────────────
        if failures:
            return PublishResult(
                replaced=False,
                mode=mode,
                metrics=metrics,
                failures=failures,
            )

        # All gates passed → atomic replace
        try:
            os.replace(staging, target_db)
        except Exception as exc:
            raise ReplaceFailed(f"os.replace failed: {exc}") from exc

        # staging is now the live target; don't unlink it in finally
        staging = Path("/dev/null")  # sentinel so finally unlink is harmless
        return PublishResult(replaced=True, mode=mode, metrics=metrics, failures=[])

    finally:
        # Clean up staging unless it was atomically replaced (sentinel trick)
        if staging != Path("/dev/null") and staging.exists():
            try:
                staging.unlink()
            except OSError:
                pass
