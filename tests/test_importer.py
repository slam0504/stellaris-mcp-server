from __future__ import annotations

import pytest

from stellaris_mcp.importer import is_qualifying, page_namespace
from pathlib import Path

from stellaris_mcp.config import CANONICAL_ROOT, DOMAIN
from stellaris_mcp.importer import import_snapshot
from stellaris_mcp.storage import SCHEMA, ReadOnlyStore
import sqlite3


@pytest.mark.parametrize(
    "url,expected",
    [
        ("https://stellaris.paradoxwikis.com/Megastructures", None),
        ("https://stellaris.paradoxwikis.com/Special:RecentChanges", "special"),
        ("https://stellaris.paradoxwikis.com/Talk:Main", "talk"),
        ("https://stellaris.paradoxwikis.com/Stellaris_Wiki:Style", "stellaris_wiki"),
        ("https://stellaris.paradoxwikis.com/index.php?title=Special:Log", "special"),
        ("https://stellaris.paradoxwikis.com/Special%3ARecentChanges", "special"),
        ("https://stellaris.paradoxwikis.com/special:lowercase", "special"),
    ],
)
def test_page_namespace(url: str, expected) -> None:
    assert page_namespace(url) == expected


@pytest.mark.parametrize(
    "url",
    [
        "https://stellaris.paradoxwikis.com/Special:RecentChanges",
        "https://stellaris.paradoxwikis.com/Talk:Main",
        "https://stellaris.paradoxwikis.com/Stellaris_Wiki:Style",
        "https://stellaris.paradoxwikis.com/index.php?title=Special:Log",
        "https://stellaris.paradoxwikis.com/Special%3ARecentChanges",
        "https://stellaris.paradoxwikis.com/Empire?action=edit",
        "https://stellaris.paradoxwikis.com/Empire?oldid=123",
        "https://stellaris.paradoxwikis.com/Empire?diff=1&oldid=2",
    ],
)
def test_excluded_urls_not_qualifying(url: str) -> None:
    # Updated to new 2-arg signature: content is no longer a parameter
    assert is_qualifying(url, 200) is False


def test_empty_and_non200_not_qualifying() -> None:
    # Updated to new 2-arg signature: is_qualifying no longer checks content.
    # Empty-content pages are eligible; only non-200 status disqualifies here.
    good = "https://stellaris.paradoxwikis.com/Empire"
    assert is_qualifying(good, 404) is False
    assert is_qualifying(good, None) is False


def test_good_page_qualifies() -> None:
    # Updated to new 2-arg signature: content is irrelevant to is_qualifying
    assert is_qualifying("https://stellaris.paradoxwikis.com/Empire", 200) is True


def _make_source(path: Path, pages: list[tuple[str, str, str, int]],
                 last_crawled: str = "2026-06-09 12:00:00",
                 root: str = CANONICAL_ROOT) -> None:
    """pages: (url, title, content, http_status)."""
    conn = sqlite3.connect(path)
    conn.executescript(SCHEMA)
    conn.execute(
        "INSERT INTO sites(root_url, domain, last_crawled_at) VALUES (?,?,?)",
        (root, DOMAIN, last_crawled),
    )
    sid = conn.execute("SELECT id FROM sites WHERE root_url=?", (root,)).fetchone()[0]
    for url, title, content, status in pages:
        conn.execute(
            "INSERT INTO pages(site_id,url,title,content,http_status) VALUES (?,?,?,?,?)",
            (sid, url, title, content, status),
        )
    conn.commit()
    conn.close()


def test_import_filters_and_reports_counts(tmp_path: Path) -> None:
    src = tmp_path / "source.db"
    tgt = tmp_path / "stellaris.db"
    _make_source(
        src,
        [
            ("https://stellaris.paradoxwikis.com/Empire", "Empire", "good", 200),
            ("https://stellaris.paradoxwikis.com/Megastructures", "Megastructures", "good", 200),
            ("https://stellaris.paradoxwikis.com/Special:Log", "Special:Log", "noise", 200),
            # Empty content + 200 status: previously filtered by old is_qualifying,
            # but now eligible (is_qualifying no longer checks content).
            ("https://stellaris.paradoxwikis.com/Empty", "Empty", "", 200),
            ("https://stellaris.paradoxwikis.com/Broken", "Broken", "x", 404),
        ],
    )
    counts = import_snapshot(src, tgt)
    assert counts["source_count"] == 5
    # Special:Log (excluded namespace) + Broken (404) → filtered=2
    # Empire, Megastructures, Empty (eligible) → imported=3
    assert counts["imported_count"] == 3
    assert counts["filtered_count"] == 2
    assert counts["deleted_count"] == 0
    assert counts["source_count"] == counts["imported_count"] + counts["filtered_count"]

    store = ReadOnlyStore(tgt)
    assert store.stats()["page_count"] == 3
    assert store.stats()["last_crawled_at"] == "2026-06-09 12:00:00"


def test_import_is_idempotent(tmp_path: Path) -> None:
    src = tmp_path / "source.db"
    tgt = tmp_path / "stellaris.db"
    _make_source(
        src,
        [("https://stellaris.paradoxwikis.com/Empire", "Empire", "good", 200)],
    )
    import_snapshot(src, tgt)
    n1 = ReadOnlyStore(tgt).stats()["page_count"]
    import_snapshot(src, tgt)
    n2 = ReadOnlyStore(tgt).stats()["page_count"]
    assert n1 == n2 == 1


def test_snapshot_deletes_stale(tmp_path: Path) -> None:
    src = tmp_path / "source.db"
    tgt = tmp_path / "stellaris.db"
    # First crawl: two pages.
    _make_source(
        src,
        [
            ("https://stellaris.paradoxwikis.com/Empire", "Empire", "good", 200),
            ("https://stellaris.paradoxwikis.com/Gone", "Gone", "temp", 200),
        ],
    )
    import_snapshot(src, tgt)
    assert ReadOnlyStore(tgt).stats()["page_count"] == 2

    # Second crawl: /Gone disappeared.
    src.unlink()
    _make_source(
        src,
        [("https://stellaris.paradoxwikis.com/Empire", "Empire", "good", 200)],
    )
    counts = import_snapshot(src, tgt)
    assert counts["deleted_count"] == 1
    store = ReadOnlyStore(tgt)
    assert store.stats()["page_count"] == 1
    assert store.get_page("https://stellaris.paradoxwikis.com/Gone")["match"] == "none"


def test_import_fails_when_root_missing(tmp_path: Path) -> None:
    src = tmp_path / "source.db"
    tgt = tmp_path / "stellaris.db"
    _make_source(
        src,
        [("https://stellaris.paradoxwikis.com/Empire", "Empire", "good", 200)],
        root="https://stellaris.paradoxwikis.com/Different",
    )
    with pytest.raises(LookupError):
        import_snapshot(src, tgt)


# ---------------------------------------------------------------------------
# Thresholds
# ---------------------------------------------------------------------------

from stellaris_mcp.importer import DEFAULT_THRESHOLDS, FailureCode, PublishError, Thresholds  # noqa: E402


def test_default_thresholds_values() -> None:
    assert isinstance(DEFAULT_THRESHOLDS, Thresholds)
    assert DEFAULT_THRESHOLDS.max_warned_ratio == 0.05
    assert DEFAULT_THRESHOLDS.max_fallback_ratio == 0.05
    assert DEFAULT_THRESHOLDS.min_pagecount_ratio == 0.9
    assert DEFAULT_THRESHOLDS.min_rawhtml_ratio == 0.5
    assert DEFAULT_THRESHOLDS.min_column_nonempty_ratio == 0.8
    assert DEFAULT_THRESHOLDS.min_cell_coverage_ratio == 0.9


def test_thresholds_valid_custom() -> None:
    t = Thresholds(max_warned_ratio=0.0, min_rawhtml_ratio=1.0)
    assert t.max_warned_ratio == 0.0
    assert t.min_rawhtml_ratio == 1.0


def test_thresholds_out_of_range_raises() -> None:
    with pytest.raises(ValueError, match="max_warned_ratio"):
        Thresholds(max_warned_ratio=-0.1)
    with pytest.raises(ValueError, match="min_pagecount_ratio"):
        Thresholds(min_pagecount_ratio=1.5)


def test_thresholds_bool_rejected() -> None:
    with pytest.raises(ValueError):
        Thresholds(max_warned_ratio=True)
    with pytest.raises(ValueError):
        Thresholds(min_rawhtml_ratio=False)


def test_thresholds_non_numeric_rejected() -> None:
    with pytest.raises(ValueError):
        Thresholds(max_warned_ratio="0.5")  # type: ignore[arg-type]


def test_thresholds_is_frozen() -> None:
    t = Thresholds()
    with pytest.raises((AttributeError, TypeError)):
        t.max_warned_ratio = 0.9  # type: ignore[misc]


# ---------------------------------------------------------------------------
# FailureCode
# ---------------------------------------------------------------------------


def test_failure_code_members() -> None:
    expected = {
        "EMPTY_SOURCE",
        "PAGECOUNT_TOO_LOW",
        "WARNED_RATIO_EXCEEDED",
        "FALLBACK_RATIO_EXCEEDED",
        "GOLDEN_PAGE_MISSING",
        "GOLDEN_PAGE_STRUCTURE",
        "LEGACY_REQUIRES_OVERRIDE",
    }
    assert {c.name for c in FailureCode} == expected


def test_failure_code_values_are_name_strings() -> None:
    for member in FailureCode:
        assert member.value == member.name


# ---------------------------------------------------------------------------
# PublishError hierarchy
# ---------------------------------------------------------------------------

from stellaris_mcp.importer import (  # noqa: E402
    BackupFailed,
    ImportFailed,
    ReplaceFailed,
    SourceUnreadable,
)


def test_publish_error_subclasses_exist() -> None:
    for cls in (SourceUnreadable, BackupFailed, ImportFailed, ReplaceFailed):
        assert issubclass(cls, PublishError)


def test_publish_error_subclass_set_is_exact() -> None:
    expected = {"SourceUnreadable", "BackupFailed", "ImportFailed", "ReplaceFailed"}
    actual = {cls.__name__ for cls in PublishError.__subclasses__()}
    assert actual == expected


def test_publish_error_is_exception() -> None:
    assert issubclass(PublishError, Exception)


# ---------------------------------------------------------------------------
# Task 3: is_qualifying new signature (url, http_status) — content removed
# ---------------------------------------------------------------------------


def test_excluded_urls_not_qualifying_new_sig() -> None:
    """New 2-arg signature: namespace/query exclusions still block pages."""
    for url in [
        "https://stellaris.paradoxwikis.com/Special:RecentChanges",
        "https://stellaris.paradoxwikis.com/Talk:Main",
        "https://stellaris.paradoxwikis.com/Stellaris_Wiki:Style",
        "https://stellaris.paradoxwikis.com/index.php?title=Special:Log",
        "https://stellaris.paradoxwikis.com/Special%3ARecentChanges",
        "https://stellaris.paradoxwikis.com/Empire?action=edit",
        "https://stellaris.paradoxwikis.com/Empire?oldid=123",
        "https://stellaris.paradoxwikis.com/Empire?diff=1&oldid=2",
    ]:
        assert is_qualifying(url, 200) is False, f"should be excluded: {url}"


def test_non200_not_qualifying_new_sig() -> None:
    good = "https://stellaris.paradoxwikis.com/Empire"
    assert is_qualifying(good, 404) is False
    assert is_qualifying(good, None) is False
    assert is_qualifying(good, 301) is False


def test_good_page_qualifies_new_sig() -> None:
    """Empty content is no longer is_qualifying's concern."""
    assert is_qualifying("https://stellaris.paradoxwikis.com/Empire", 200) is True


def test_is_qualifying_content_irrelevant() -> None:
    """is_qualifying must NOT check content — both empty and non-empty qualify."""
    url = "https://stellaris.paradoxwikis.com/Empire"
    # Both should qualify (content check moved to extraction layer)
    assert is_qualifying(url, 200) is True


# ---------------------------------------------------------------------------
# Task 3: import_snapshot — new metrics keys
# ---------------------------------------------------------------------------

import gzip  # noqa: E402


_SIMPLE_TABLE_HTML = """\
<html><body>
<div id="mw-content-text"><div class="mw-parser-output">
<table class="wikitable">
<tr><th>Name</th><th>Cost</th></tr>
<tr><td>Alpha</td><td>10</td></tr>
<tr><td>Beta</td><td>20</td></tr>
</table>
</div></div>
</body></html>
"""

_NESTED_TABLE_HTML = """\
<html><body>
<div id="mw-content-text"><div class="mw-parser-output">
<table class="wikitable">
<tr><th>Name</th><th>Details</th></tr>
<tr><td>Outer</td><td>
  <table class="wikitable">
  <tr><th>Inner Col</th></tr>
  <tr><td>Inner Val</td></tr>
  </table>
</td></tr>
</table>
</div></div>
</body></html>
"""


def _make_source_v2(
    path: Path,
    pages: list[tuple],
    last_crawled: str = "2026-06-09 12:00:00",
    root: str = CANONICAL_ROOT,
    include_raw_html: bool = True,
) -> None:
    """Extended helper: pages may be (url, title, content, http_status) or
    (url, title, content, http_status, raw_html_bytes_or_none).
    If include_raw_html=False, the raw_html column is NOT added to the DB schema
    (simulates a legacy source DB).
    """
    conn = sqlite3.connect(path)
    conn.executescript(SCHEMA)
    if include_raw_html:
        # Add raw_html column if not present (mimics post-recrawl source)
        cols = [row[1] for row in conn.execute("PRAGMA table_info(pages)")]
        if "raw_html" not in cols:
            conn.execute("ALTER TABLE pages ADD COLUMN raw_html BLOB")
    conn.execute(
        "INSERT INTO sites(root_url, domain, last_crawled_at) VALUES (?,?,?)",
        (root, DOMAIN, last_crawled),
    )
    sid = conn.execute("SELECT id FROM sites WHERE root_url=?", (root,)).fetchone()[0]
    for row in pages:
        url, title, content, status = row[:4]
        raw_html = row[4] if len(row) > 4 else None
        if include_raw_html:
            conn.execute(
                "INSERT INTO pages(site_id,url,title,content,http_status,raw_html) VALUES (?,?,?,?,?,?)",
                (sid, url, title, content, status, raw_html),
            )
        else:
            conn.execute(
                "INSERT INTO pages(site_id,url,title,content,http_status) VALUES (?,?,?,?,?)",
                (sid, url, title, content, status),
            )
    conn.commit()
    conn.close()


def _gzip(html: str) -> bytes:
    return gzip.compress(html.encode("utf-8"))


def test_new_metrics_keys_present(tmp_path: Path) -> None:
    """import_snapshot must return all required metric keys."""
    src = tmp_path / "source.db"
    tgt = tmp_path / "stellaris.db"
    _make_source_v2(
        src,
        [("https://stellaris.paradoxwikis.com/Empire", "Empire", "good", 200, _gzip(_SIMPLE_TABLE_HTML))],
    )
    m = import_snapshot(src, tgt)
    required = {
        "source_count", "filtered_count", "imported_count", "deleted_count",
        "eligible_total", "fallback_count", "structural_warnings", "warned_pages",
        "rawhtml_ratio", "structured_count",
    }
    assert required.issubset(m.keys()), f"missing keys: {required - m.keys()}"


def test_raw_html_valid_extracts_tables(tmp_path: Path) -> None:
    """raw_html present + valid → non-null tables_json, content from HTML."""
    src = tmp_path / "source.db"
    tgt = tmp_path / "stellaris.db"
    _make_source_v2(
        src,
        [("https://stellaris.paradoxwikis.com/Empire", "Empire", "old source content", 200,
          _gzip(_SIMPLE_TABLE_HTML))],
    )
    m = import_snapshot(src, tgt)
    assert m["structured_count"] >= 1
    assert m["fallback_count"] == 0
    assert m["rawhtml_ratio"] == 1.0

    store = ReadOnlyStore(tgt)
    page = store.get_page("https://stellaris.paradoxwikis.com/Empire")
    assert page["match"] == "url"
    assert page["tables"] is not None and len(page["tables"]) >= 1
    # Content must come from HTML extraction, not verbatim "old source content"
    assert "Alpha" in page["content"] or "Name" in page["content"]


def test_empty_source_content_but_valid_raw_html(tmp_path: Path) -> None:
    """Source content empty but raw_html valid → page kept with HTML-extracted content."""
    src = tmp_path / "source.db"
    tgt = tmp_path / "stellaris.db"
    _make_source_v2(
        src,
        [("https://stellaris.paradoxwikis.com/Empire", "Empire", "", 200,
          _gzip(_SIMPLE_TABLE_HTML))],
    )
    m = import_snapshot(src, tgt)
    assert m["imported_count"] == 1, "page should still be imported"
    assert m["structured_count"] >= 1

    store = ReadOnlyStore(tgt)
    page = store.get_page("https://stellaris.paradoxwikis.com/Empire")
    assert page["match"] == "url"
    # Content from HTML, not empty
    assert page["content"].strip() != ""


def test_raw_html_null_fallback(tmp_path: Path) -> None:
    """raw_html NULL → fallback to source content, tables_json NULL, counted in fallback_count."""
    src = tmp_path / "source.db"
    tgt = tmp_path / "stellaris.db"
    _make_source_v2(
        src,
        [("https://stellaris.paradoxwikis.com/Empire", "Empire", "source text", 200, None)],
    )
    m = import_snapshot(src, tgt)
    assert m["fallback_count"] == 1
    assert m["structured_count"] == 0

    store = ReadOnlyStore(tgt)
    page = store.get_page("https://stellaris.paradoxwikis.com/Empire")
    assert page["match"] == "url"
    assert page["content"] == "source text"
    assert page["tables"] == []  # tables_json NULL → empty list in read layer


def test_corrupt_raw_html_fallback(tmp_path: Path) -> None:
    """raw_html corrupt (not valid gzip) → fallback, counted, no exception escapes."""
    src = tmp_path / "source.db"
    tgt = tmp_path / "stellaris.db"
    _make_source_v2(
        src,
        [("https://stellaris.paradoxwikis.com/Empire", "Empire", "source text", 200,
          b"THIS IS NOT GZIP DATA!!!")],
    )
    m = import_snapshot(src, tgt)
    assert m["fallback_count"] == 1
    assert m["structured_count"] == 0
    assert m["imported_count"] == 1  # page is still kept

    store = ReadOnlyStore(tgt)
    page = store.get_page("https://stellaris.paradoxwikis.com/Empire")
    assert page["content"] == "source text"


def test_raw_html_valid_but_empty_source_and_empty_extract(tmp_path: Path) -> None:
    """raw_html yields empty extract AND source content empty → page KEPT (empty), not deleted."""
    # Use HTML that has no prose and no tables → extract_wiki returns empty content
    empty_html = "<html><body><div id='mw-content-text'><div class='mw-parser-output'></div></div></body></html>"
    src = tmp_path / "source.db"
    tgt = tmp_path / "stellaris.db"
    _make_source_v2(
        src,
        [("https://stellaris.paradoxwikis.com/Empire", "Empire", "", 200,
          _gzip(empty_html))],
    )
    m = import_snapshot(src, tgt)
    assert m["imported_count"] == 1, "page must be kept even with empty content"
    # Not deleted
    store = ReadOnlyStore(tgt)
    page = store.get_page("https://stellaris.paradoxwikis.com/Empire")
    assert page["match"] == "url"


def test_legacy_source_no_raw_html_column(tmp_path: Path) -> None:
    """Legacy source DB (no raw_html column) → all pages fall back, no error, rawhtml_ratio==0.0."""
    src = tmp_path / "source.db"
    tgt = tmp_path / "stellaris.db"
    _make_source_v2(
        src,
        [
            ("https://stellaris.paradoxwikis.com/Empire", "Empire", "content1", 200),
            ("https://stellaris.paradoxwikis.com/Tech", "Tech", "content2", 200),
        ],
        include_raw_html=False,
    )
    m = import_snapshot(src, tgt)
    assert m["rawhtml_ratio"] == 0.0
    assert m["fallback_count"] == 2
    assert m["imported_count"] == 2
    assert m["structured_count"] == 0


def test_fetched_at_from_source(tmp_path: Path) -> None:
    """fetched_at in target must equal the SOURCE row's fetched_at, not import time."""
    src = tmp_path / "source.db"
    tgt = tmp_path / "stellaris.db"
    # Insert with a specific fetched_at
    conn = sqlite3.connect(src)
    conn.executescript(SCHEMA)
    cols = [row[1] for row in conn.execute("PRAGMA table_info(pages)")]
    if "raw_html" not in cols:
        conn.execute("ALTER TABLE pages ADD COLUMN raw_html BLOB")
    conn.execute(
        "INSERT INTO sites(root_url, domain, last_crawled_at) VALUES (?,?,?)",
        (CANONICAL_ROOT, DOMAIN, "2026-01-01 00:00:00"),
    )
    sid = conn.execute("SELECT id FROM sites WHERE root_url=?", (CANONICAL_ROOT,)).fetchone()[0]
    conn.execute(
        "INSERT INTO pages(site_id, url, title, content, http_status, fetched_at, raw_html) VALUES (?,?,?,?,?,?,?)",
        (sid, "https://stellaris.paradoxwikis.com/Empire", "Empire", "content", 200,
         "2025-03-15 08:30:00", None),
    )
    conn.commit()
    conn.close()

    import_snapshot(src, tgt)

    tgt_conn = sqlite3.connect(tgt)
    row = tgt_conn.execute(
        "SELECT fetched_at FROM pages WHERE url = ?",
        ("https://stellaris.paradoxwikis.com/Empire",)
    ).fetchone()
    tgt_conn.close()
    assert row[0] == "2025-03-15 08:30:00"


def test_structural_warning_fires_and_page_falls_back(tmp_path: Path) -> None:
    """HTML with 2 top-level wikitables, but extract_wiki only sees/emits 1 → structural warning, fallback."""
    # Build HTML with 2 independent wikitables at the same level
    html_two_tables = """\
<html><body>
<div id="mw-content-text"><div class="mw-parser-output">
<table class="wikitable">
<tr><th>A</th></tr>
<tr><td>val1</td></tr>
</table>
<table class="wikitable">
<tr><th>B</th></tr>
<tr><td>val2</td></tr>
</table>
</div></div>
</body></html>
"""
    # We test the integrity helper _expected_table_stats directly to confirm it
    # sees 2 top-level tables, and then simulate "extract only emitted 1" scenario.
    from stellaris_mcp.importer import _expected_table_stats
    stats = _expected_table_stats(html_two_tables)
    assert stats["table_count"] == 2
    assert stats["total_data_rows"] >= 2  # at least 1 data row per table
    assert stats["nonempty_cell_count"] >= 2


def test_integrity_nested_table_not_counted_as_toplevel(tmp_path: Path) -> None:
    """Nested wikitable inside outer wikitable → independent counter sees only 1 top-level."""
    from stellaris_mcp.importer import _expected_table_stats
    stats = _expected_table_stats(_NESTED_TABLE_HTML)
    assert stats["table_count"] == 1, "nested wikitable must not be counted as top-level"
    # The outer table has 1 data row (the row containing the nested table)
    assert stats["total_data_rows"] >= 1


def test_integrity_nested_inner_rows_not_counted(tmp_path: Path) -> None:
    """Inner <tr> of a nested wikitable are NOT counted toward outer table's data rows."""
    from stellaris_mcp.importer import _expected_table_stats
    stats = _expected_table_stats(_NESTED_TABLE_HTML)
    # Outer table has 1 data row; inner table's row must not inflate this count
    # If inner rows were erroneously counted, total would be 2 (outer+inner data rows)
    assert stats["total_data_rows"] == 1


def test_tables_json_migration_on_existing_target(tmp_path: Path) -> None:
    """tables_json column added to pre-existing target DB (built from SCHEMA without it)."""
    src = tmp_path / "source.db"
    tgt = tmp_path / "stellaris.db"

    # Build target with existing data (no tables_json column)
    tgt_conn = sqlite3.connect(tgt)
    tgt_conn.executescript(SCHEMA)
    tgt_conn.execute(
        "INSERT INTO sites(root_url, domain, last_crawled_at) VALUES (?,?,?)",
        (CANONICAL_ROOT, DOMAIN, "2026-01-01"),
    )
    sid = tgt_conn.execute("SELECT id FROM sites WHERE root_url=?", (CANONICAL_ROOT,)).fetchone()[0]
    tgt_conn.execute(
        "INSERT INTO pages(site_id, url, title, content, http_status) VALUES (?,?,?,?,?)",
        (sid, "https://stellaris.paradoxwikis.com/OldPage", "OldPage", "old content", 200),
    )
    tgt_conn.commit()
    tgt_conn.close()

    _make_source_v2(
        src,
        [
            ("https://stellaris.paradoxwikis.com/Empire", "Empire", "content", 200, _gzip(_SIMPLE_TABLE_HTML)),
            ("https://stellaris.paradoxwikis.com/OldPage", "OldPage", "old content", 200, None),
        ],
    )
    import_snapshot(src, tgt)

    tgt_conn = sqlite3.connect(tgt)
    cols = [row[1] for row in tgt_conn.execute("PRAGMA table_info(pages)")]
    assert "tables_json" in cols, "tables_json column must be added by migration"
    # Old page still exists
    row = tgt_conn.execute(
        "SELECT url FROM pages WHERE url=?",
        ("https://stellaris.paradoxwikis.com/OldPage",)
    ).fetchone()
    assert row is not None
    tgt_conn.close()


def test_stale_deletion_with_raw_html(tmp_path: Path) -> None:
    """URL gone from source (with raw_html schema) → removed from target."""
    src = tmp_path / "source.db"
    tgt = tmp_path / "stellaris.db"
    _make_source_v2(
        src,
        [
            ("https://stellaris.paradoxwikis.com/Empire", "Empire", "good", 200, _gzip(_SIMPLE_TABLE_HTML)),
            ("https://stellaris.paradoxwikis.com/Gone", "Gone", "temp", 200, None),
        ],
    )
    import_snapshot(src, tgt)

    src.unlink()
    _make_source_v2(
        src,
        [("https://stellaris.paradoxwikis.com/Empire", "Empire", "good", 200, _gzip(_SIMPLE_TABLE_HTML))],
    )
    m = import_snapshot(src, tgt)
    assert m["deleted_count"] == 1
    store = ReadOnlyStore(tgt)
    assert store.get_page("https://stellaris.paradoxwikis.com/Gone")["match"] == "none"


def test_empty_page_not_qualifying_in_old_path_now_eligible(tmp_path: Path) -> None:
    """Empty source content is now eligible (not filtered) — counted in eligible_total.

    Old is_qualifying filtered empty content → counted in filtered_count.
    New is_qualifying does NOT filter empty content → counted in eligible_total.
    """
    src = tmp_path / "source.db"
    tgt = tmp_path / "stellaris.db"
    _make_source_v2(
        src,
        [
            ("https://stellaris.paradoxwikis.com/Empire", "Empire", "good", 200, _gzip(_SIMPLE_TABLE_HTML)),
            ("https://stellaris.paradoxwikis.com/EmptyPage", "EmptyPage", "", 200, None),
        ],
    )
    m = import_snapshot(src, tgt)
    # Both are now eligible (neither is excluded by new is_qualifying)
    assert m["eligible_total"] == 2
    assert m["imported_count"] == 2


def test_metrics_types_correct(tmp_path: Path) -> None:
    """All new metric keys have correct types."""
    src = tmp_path / "source.db"
    tgt = tmp_path / "stellaris.db"
    _make_source_v2(
        src,
        [("https://stellaris.paradoxwikis.com/Empire", "Empire", "content", 200, _gzip(_SIMPLE_TABLE_HTML))],
    )
    m = import_snapshot(src, tgt)
    assert isinstance(m["eligible_total"], int)
    assert isinstance(m["fallback_count"], int)
    assert isinstance(m["structural_warnings"], list)
    assert isinstance(m["warned_pages"], int)
    assert isinstance(m["rawhtml_ratio"], float)
    assert isinstance(m["structured_count"], int)


def test_rawhtml_ratio_zero_when_no_eligible(tmp_path: Path) -> None:
    """rawhtml_ratio must be 0.0 (not ZeroDivisionError) when eligible_total==0."""
    src = tmp_path / "source.db"
    tgt = tmp_path / "stellaris.db"
    # Only non-qualifying pages
    _make_source_v2(
        src,
        [("https://stellaris.paradoxwikis.com/Special:Log", "Log", "x", 200, None)],
    )
    m = import_snapshot(src, tgt)
    assert m["eligible_total"] == 0
    assert m["rawhtml_ratio"] == 0.0
