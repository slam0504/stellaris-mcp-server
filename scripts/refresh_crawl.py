"""Orchestrate a full Stellaris-wiki recrawl into a fresh source DB, gate the
crawl, then publish atomically.

Flow:
  1. Preflight: assert the installed web-search code supports raw_html — fail
     fast rather than spend hours crawling on pre-raw_html code.
  2. Pick a fresh timestamped source DB (never reuse a prior crawl's file).
  3. Subprocess the standalone `web-search-crawl` CLI with an explicit --db so
     no long-running server env is involved; parameters override the CLI's
     small defaults (max_pages=200/max_depth=3 can't reach the ~1480 canonical
     pages).
  4. Early-stop raw_html gate: if the new source has ~no raw_html, the crawl ran
     on old code — stop before the slow import/publish tail.
  5. Crawl acceptance gates: lower page-count bound vs the live canonical
     snapshot, raw_html non-empty ratio, and an Origin-page spot check. Only
     when these pass is the fresh file promoted to the stable source path.
  6. Deliver to publish_snapshot, which runs its own import acceptance gates and
     atomically replaces the live query DB.
"""

from __future__ import annotations

import argparse
import gzip
import inspect
import shutil
import sqlite3
import subprocess
import sys
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from stellaris_mcp.config import CANONICAL_ROOT  # noqa: E402
from stellaris_mcp.importer import (  # noqa: E402
    _count_canonical_pages,
    is_qualifying,
    publish_snapshot,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
DATA_DIR = REPO_ROOT / "data"
TARGET_DB = DATA_DIR / "stellaris.db"
STABLE_SOURCE_DB = DATA_DIR / "_crawl_source.db"

# Crawl parameters — must override the CLI's small defaults to reach the full
# wiki (see plan stage 2). max_pages headroom above canonical ~1480 doubles as a
# wall-clock ceiling at delay=15s/page, concurrency=1.
CRAWL_URL = CANONICAL_ROOT
MAX_PAGES = 2000
MAX_DEPTH = 6
DELAY_SECONDS = 15.0
CONCURRENCY = 1

# Early-stop: below this raw_html ratio the crawl ran on pre-raw_html code.
MIN_RAWHTML_RATIO_EARLY_STOP = 0.5
# Crawl acceptance gates.
MIN_RAWHTML_NONEMPTY_RATIO = 0.95
MIN_PAGECOUNT_RATIO = 0.9
# Advisory only (not a hard gate): the new looser is_qualifying is wider than
# the old baseline filter, so a fixed upper bound would spuriously reject.
MAX_PAGECOUNT_RATIO_ADVISORY = 1.5

SPOT_CHECK_URL = "https://stellaris.paradoxwikis.com/Origin"
SPOT_CHECK_TOKEN = "Storm Chasers"


class RefreshError(RuntimeError):
    """Operational failure that should halt the refresh (keeps the old snapshot)."""


def assert_raw_html_capability() -> None:
    """Fail fast unless the importable web-search code supports raw_html.

    Checks the `raw_html` parameter on Storage.upsert_page and the presence of
    the standalone crawl CLI. Cheaper and more robust than building a probe DB.
    """
    try:
        from web_search_mcp import crawl_cli  # noqa: F401
        from web_search_mcp.storage import Storage
    except ImportError as e:
        raise RefreshError(
            "web-search package not importable — install web-search-mcp-server "
            f"with raw_html crawl support before recrawling ({e})"
        ) from e
    if "raw_html" not in inspect.signature(Storage.upsert_page).parameters:
        raise RefreshError(
            "installed web-search lacks raw_html support — deploy stage-1 "
            "(raw_html) code before recrawling"
        )


def pick_fresh_crawl_db(data_dir: Path, now: datetime | None = None) -> Path:
    """Return a fresh timestamped crawl-source path under *data_dir*.

    Raises FileExistsError if the computed path already exists, so a prior
    crawl's DB is never silently reused.
    """
    now = now or datetime.now(timezone.utc)
    stamp = now.strftime("%Y%m%dT%H%M%SZ")
    path = Path(data_dir) / f"_crawl_source.{stamp}.db"
    if path.exists():
        raise FileExistsError(f"fresh crawl DB already exists, refusing to reuse: {path}")
    return path


def build_crawl_argv(source_db: Path) -> list[str]:
    # Invoke the crawl CLI as a module on the *current* interpreter rather than
    # relying on the `web-search-crawl` console script being on PATH (it only is
    # when the venv is activated). preflight already asserted importability.
    return [
        sys.executable, "-m", "web_search_mcp.crawl_cli",
        "--url", CRAWL_URL,
        "--db", str(source_db),
        "--max-pages", str(MAX_PAGES),
        "--max-depth", str(MAX_DEPTH),
        "--delay", str(DELAY_SECONDS),
        "--concurrency", str(CONCURRENCY),
        "--respect-robots",
    ]


def run_crawl(
    source_db: Path,
    runner: Callable[[list[str]], subprocess.CompletedProcess] | None = None,
) -> None:
    """Invoke the standalone web-search crawl CLI for *source_db*."""
    argv = build_crawl_argv(source_db)
    runner = runner or (lambda a: subprocess.run(a, check=True))
    result = runner(argv)
    if result is not None and getattr(result, "returncode", 0) != 0:
        raise RefreshError(f"crawl CLI exited with code {result.returncode}")


@dataclass(frozen=True)
class SourceMeasurement:
    source_count: int
    eligible_total: int
    rawhtml_nonempty: int
    rawhtml_ratio: float
    spot_check_present: bool


def _connect_ro(db_path: Path) -> sqlite3.Connection:
    uri = Path(db_path).resolve().as_uri() + "?mode=ro"
    conn = sqlite3.connect(uri, uri=True)
    conn.row_factory = sqlite3.Row
    return conn


def measure_source(
    source_db: Path,
    spot_check_url: str = SPOT_CHECK_URL,
    spot_check_token: str = SPOT_CHECK_TOKEN,
) -> SourceMeasurement:
    """Measure the freshly crawled source DB without running a full import.

    Mirrors importer.import_snapshot's eligibility/raw_html accounting so the
    gate decision matches what publish would later see.
    """
    conn = _connect_ro(source_db)
    try:
        site = conn.execute(
            "SELECT id FROM sites WHERE root_url = ?", (CANONICAL_ROOT,)
        ).fetchone()
        if site is None:
            raise RefreshError(f"no source site with root_url={CANONICAL_ROOT!r}")
        site_id = site["id"]
        cols = [r[1] for r in conn.execute("PRAGMA table_info(pages)")]
        has_raw = "raw_html" in cols
        select = "url, http_status" + (", raw_html" if has_raw else "")
        rows = conn.execute(
            f"SELECT {select} FROM pages WHERE site_id = ?", (site_id,)
        ).fetchall()
        spot_present = False
        if has_raw:
            srow = conn.execute(
                "SELECT raw_html FROM pages WHERE site_id = ? AND url = ?",
                (site_id, spot_check_url),
            ).fetchone()
            if srow is not None and srow["raw_html"]:
                spot_present = _decompressed_contains(srow["raw_html"], spot_check_token)
    finally:
        conn.close()

    source_count = len(rows)
    eligible = [r for r in rows if is_qualifying(r["url"], r["http_status"])]
    eligible_total = len(eligible)
    rawhtml_nonempty = sum(1 for r in eligible if has_raw and r["raw_html"])
    rawhtml_ratio = rawhtml_nonempty / eligible_total if eligible_total else 0.0
    return SourceMeasurement(
        source_count=source_count,
        eligible_total=eligible_total,
        rawhtml_nonempty=rawhtml_nonempty,
        rawhtml_ratio=rawhtml_ratio,
        spot_check_present=spot_present,
    )


def _decompressed_contains(blob: bytes, token: str) -> bool:
    try:
        text = gzip.decompress(blob).decode("utf-8", "replace")
    except (OSError, EOFError):
        return False
    return token in text


@dataclass
class CrawlGateResult:
    passed: bool
    failures: list[str] = field(default_factory=list)
    advisories: list[str] = field(default_factory=list)


def evaluate_crawl(m: SourceMeasurement, live_count: int) -> CrawlGateResult:
    """Pure crawl-acceptance decision (testable, no I/O).

    Hard gates: page-count lower bound vs live canonical, raw_html non-empty
    ratio, and the Origin spot check. The upper page-count bound is advisory.
    """
    failures: list[str] = []
    advisories: list[str] = []

    if live_count > 0:
        lower = MIN_PAGECOUNT_RATIO * live_count
        if m.eligible_total < lower:
            failures.append(
                f"eligible_total {m.eligible_total} < {MIN_PAGECOUNT_RATIO:.0%} of "
                f"live canonical {live_count} ({lower:.0f}) — likely a truncated crawl"
            )
        upper = MAX_PAGECOUNT_RATIO_ADVISORY * live_count
        if m.eligible_total > upper:
            advisories.append(
                f"eligible_total {m.eligible_total} > {MAX_PAGECOUNT_RATIO_ADVISORY:.1f}x "
                f"live canonical {live_count} ({upper:.0f}) — unexpected surge, inspect"
            )
    else:
        advisories.append(
            "no live canonical baseline — skipping page-count lower bound (first crawl)"
        )

    if m.rawhtml_ratio < MIN_RAWHTML_NONEMPTY_RATIO:
        failures.append(
            f"raw_html non-empty ratio {m.rawhtml_ratio:.3f} < "
            f"{MIN_RAWHTML_NONEMPTY_RATIO} ({m.rawhtml_nonempty}/{m.eligible_total})"
        )

    if not m.spot_check_present:
        failures.append(
            f"spot check failed — {SPOT_CHECK_URL} raw HTML missing or lacks "
            f"{SPOT_CHECK_TOKEN!r}"
        )

    return CrawlGateResult(passed=not failures, failures=failures, advisories=advisories)


def _publish_and_report(source_db: Path, target_db: Path) -> int:
    result = publish_snapshot(source_db, target_db)
    m = result.metrics
    print(f"replaced       = {result.replaced}")
    print(f"mode           = {result.mode}")
    print(f"eligible_total = {m['eligible_total']}")
    print(f"imported_count = {m['imported_count']}")
    print(f"rawhtml_ratio  = {m['rawhtml_ratio']:.3f}")
    print(f"fallback_count = {m['fallback_count']}")
    print(f"warned_pages   = {m['warned_pages']}")
    if not result.replaced:
        print("PUBLISH REJECTED — failure(s):")
        for f in result.failures:
            print(f"  {f.code.value}: {f.detail}")
        return 1
    print(f"target DB      = {target_db}")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="refresh_crawl", description="Recrawl Stellaris wiki and publish atomically."
    )
    parser.add_argument(
        "--skip-crawl",
        metavar="SOURCE_DB",
        help="Skip crawling; gate and publish an existing source DB (for reruns).",
    )
    args = parser.parse_args(argv)

    assert_raw_html_capability()

    if args.skip_crawl:
        fresh = Path(args.skip_crawl)
        if not fresh.exists():
            raise RefreshError(f"--skip-crawl source not found: {fresh}")
    else:
        fresh = pick_fresh_crawl_db(DATA_DIR)
        print(f"crawling into {fresh} ...")
        run_crawl(fresh)

    m = measure_source(fresh)
    print(
        f"measured: source={m.source_count} eligible={m.eligible_total} "
        f"rawhtml_ratio={m.rawhtml_ratio:.3f} spot_check={m.spot_check_present}"
    )

    if m.rawhtml_ratio < MIN_RAWHTML_RATIO_EARLY_STOP:
        raise RefreshError(
            f"early stop: raw_html ratio {m.rawhtml_ratio:.3f} < "
            f"{MIN_RAWHTML_RATIO_EARLY_STOP} — the recrawl ran on pre-raw_html code; "
            f"kept fresh DB at {fresh} for inspection"
        )

    live_count = _count_canonical_pages(TARGET_DB)
    gate = evaluate_crawl(m, live_count)
    for note in gate.advisories:
        print(f"  advisory: {note}")
    if not gate.passed:
        print("CRAWL REJECTED — keeping previous snapshot:")
        for f in gate.failures:
            print(f"  {f}")
        raise RefreshError("crawl acceptance gates failed")

    # Promote the gated fresh crawl to the stable source path, then publish.
    shutil.move(str(fresh), str(STABLE_SOURCE_DB))
    print(f"promoted fresh crawl -> {STABLE_SOURCE_DB}")
    return _publish_and_report(STABLE_SOURCE_DB, TARGET_DB)


if __name__ == "__main__":
    raise SystemExit(main())
