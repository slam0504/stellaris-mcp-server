from __future__ import annotations

import enum
import sqlite3
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlparse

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
        for field in (
            "max_warned_ratio",
            "max_fallback_ratio",
            "min_pagecount_ratio",
            "min_rawhtml_ratio",
            "min_column_nonempty_ratio",
            "min_cell_coverage_ratio",
        ):
            v = getattr(self, field)
            if isinstance(v, bool) or not isinstance(v, (int, float)):
                raise ValueError(f"{field} must be a float in [0.0, 1.0], got {v!r}")
            if not (0.0 <= v <= 1.0):
                raise ValueError(f"{field} must be in [0.0, 1.0], got {v!r}")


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


def is_qualifying(url: str, content: str | None, http_status: int | None) -> bool:
    if http_status != 200:
        return False
    if content is None or not content.strip():
        return False
    if page_namespace(url) in EXCLUDED_NAMESPACES:
        return False
    if _has_excluded_query(url):
        return False
    return True


def _read_only_uri(path: Path) -> str:
    return path.resolve().as_uri() + "?mode=ro"


def import_snapshot(source_db: Path, target_db: Path) -> dict:
    """Filtered snapshot sync from web-search source DB into the local query DB.

    Selects the source site by exact canonical root_url (fails if absent or
    duplicated). Within a single transaction: upserts qualifying pages, deletes
    target pages no longer present in the qualifying set, and copies the source
    site's last_crawled_at. Returns source/filtered/imported/deleted counts.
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
        rows = src.execute(
            "SELECT url, title, content, http_status FROM pages WHERE site_id = ?",
            (src_site_id,),
        ).fetchall()
    finally:
        src.close()

    source_count = len(rows)
    qualifying = [
        r for r in rows if is_qualifying(r["url"], r["content"], r["http_status"])
    ]
    filtered_count = source_count - len(qualifying)
    qualifying_urls = {r["url"] for r in qualifying}

    target_db.parent.mkdir(parents=True, exist_ok=True)
    tgt = sqlite3.connect(target_db)
    tgt.row_factory = sqlite3.Row
    try:
        tgt.executescript(SCHEMA)
        with tgt:  # single transaction (commit on success / rollback on error)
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
            stale = existing - qualifying_urls
            for url in stale:
                tgt.execute(
                    "DELETE FROM pages WHERE site_id = ? AND url = ?",
                    (tgt_site_id, url),
                )

            for r in qualifying:
                tgt.execute(
                    "INSERT INTO pages(site_id, url, title, content, http_status, fetched_at) "
                    "VALUES (?,?,?,?,?, datetime('now')) "
                    "ON CONFLICT(site_id, url) DO UPDATE SET "
                    "  title=excluded.title, content=excluded.content, "
                    "  http_status=excluded.http_status, fetched_at=excluded.fetched_at",
                    (tgt_site_id, r["url"], r["title"], r["content"], r["http_status"]),
                )
    finally:
        tgt.close()

    return {
        "source_count": source_count,
        "filtered_count": filtered_count,
        "imported_count": len(qualifying),
        "deleted_count": len(stale),
    }
