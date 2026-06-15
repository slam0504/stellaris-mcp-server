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
    assert is_qualifying(url, "some content", 200) is False


def test_empty_and_non200_not_qualifying() -> None:
    good = "https://stellaris.paradoxwikis.com/Empire"
    assert is_qualifying(good, "", 200) is False
    assert is_qualifying(good, "   ", 200) is False
    assert is_qualifying(good, None, 200) is False
    assert is_qualifying(good, "content", 404) is False


def test_good_page_qualifies() -> None:
    assert is_qualifying(
        "https://stellaris.paradoxwikis.com/Empire", "real content", 200
    ) is True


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
            ("https://stellaris.paradoxwikis.com/Empty", "Empty", "", 200),
            ("https://stellaris.paradoxwikis.com/Broken", "Broken", "x", 404),
        ],
    )
    counts = import_snapshot(src, tgt)
    assert counts["source_count"] == 5
    assert counts["imported_count"] == 2
    assert counts["filtered_count"] == 3
    assert counts["deleted_count"] == 0
    assert counts["source_count"] == counts["imported_count"] + counts["filtered_count"]

    store = ReadOnlyStore(tgt)
    assert store.stats()["page_count"] == 2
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
