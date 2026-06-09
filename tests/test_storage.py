from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from stellaris_mcp.config import CANONICAL_ROOT, DOMAIN
from stellaris_mcp.storage import SCHEMA, ReadOnlyStore


def _make_db(path: Path, pages: list[tuple[str, str, str]]) -> None:
    """pages: list of (url, title, content)."""
    conn = sqlite3.connect(path)
    conn.executescript(SCHEMA)
    conn.execute(
        "INSERT INTO sites(root_url, domain, last_crawled_at) VALUES (?,?,?)",
        (CANONICAL_ROOT, DOMAIN, "2026-06-09 00:00:00"),
    )
    site_id = conn.execute(
        "SELECT id FROM sites WHERE root_url=?", (CANONICAL_ROOT,)
    ).fetchone()[0]
    for url, title, content in pages:
        conn.execute(
            "INSERT INTO pages(site_id, url, title, content, http_status) "
            "VALUES (?,?,?,?,200)",
            (site_id, url, title, content),
        )
    conn.commit()
    conn.close()


@pytest.fixture()
def db(tmp_path: Path) -> Path:
    path = tmp_path / "stellaris.db"
    _make_db(
        path,
        [
            ("https://stellaris.paradoxwikis.com/Megastructures", "Megastructures",
             "Dyson Sphere and ring world content"),
            ("https://stellaris.paradoxwikis.com/Traditions", "Traditions",
             "tradition trees and unity"),
        ],
    )
    return path


def test_missing_db_fails_fast(tmp_path: Path) -> None:
    with pytest.raises(Exception):
        ReadOnlyStore(tmp_path / "nope.db")


def test_search_returns_hits(db: Path) -> None:
    store = ReadOnlyStore(db)
    hits = store.search("Dyson")
    assert len(hits) == 1
    assert hits[0]["title"] == "Megastructures"
    assert "url" in hits[0] and "snippet" in hits[0] and "score" in hits[0]


def test_search_rejects_bad_limit(db: Path) -> None:
    store = ReadOnlyStore(db)
    for bad in (0, -1, 51, 1.5):
        with pytest.raises(ValueError):
            store.search("Dyson", limit=bad)  # type: ignore[arg-type]


def test_connection_is_read_only(db: Path) -> None:
    store = ReadOnlyStore(db)
    with store._connect() as conn:  # noqa: SLF001 - test inspects read-only guarantee
        with pytest.raises(sqlite3.OperationalError):
            conn.execute("INSERT INTO pages(site_id,url) VALUES (1,'x')")


@pytest.fixture()
def db_dupe(tmp_path: Path) -> Path:
    path = tmp_path / "dupe.db"
    _make_db(
        path,
        [
            ("https://stellaris.paradoxwikis.com/Ascension", "Ascension",
             "unique page about ascension"),
            ("https://stellaris.paradoxwikis.com/Mod", "Patch", "patch one"),
            ("https://stellaris.paradoxwikis.com/Mod2", "Patch", "patch two"),
        ],
    )
    return path


def test_get_page_by_exact_url(db_dupe: Path) -> None:
    store = ReadOnlyStore(db_dupe)
    res = store.get_page("https://stellaris.paradoxwikis.com/Ascension")
    assert res["match"] == "url"
    assert "ascension" in res["content"]


def test_get_page_by_unique_title(db_dupe: Path) -> None:
    store = ReadOnlyStore(db_dupe)
    res = store.get_page("Ascension")
    assert res["match"] == "title"
    assert "ascension" in res["content"]


def test_get_page_ambiguous_title_returns_candidates(db_dupe: Path) -> None:
    store = ReadOnlyStore(db_dupe)
    res = store.get_page("Patch")
    assert res["match"] == "ambiguous"
    assert set(res["candidates"]) == {
        "https://stellaris.paradoxwikis.com/Mod",
        "https://stellaris.paradoxwikis.com/Mod2",
    }
    assert "content" not in res


def test_get_page_not_found(db_dupe: Path) -> None:
    store = ReadOnlyStore(db_dupe)
    res = store.get_page("Nonexistent")
    assert res["match"] == "none"


def test_list_pages_orders_by_title(db: Path) -> None:
    store = ReadOnlyStore(db)
    rows = store.list_pages()
    titles = [r["title"] for r in rows]
    assert titles == sorted(titles)
    assert all("url" in r and "title" in r for r in rows)


def test_list_pages_offset(db: Path) -> None:
    store = ReadOnlyStore(db)
    first = store.list_pages(limit=1, offset=0)
    second = store.list_pages(limit=1, offset=1)
    assert first[0]["url"] != second[0]["url"]


def test_list_pages_rejects_bad_args(db: Path) -> None:
    store = ReadOnlyStore(db)
    with pytest.raises(ValueError):
        store.list_pages(limit=0)
    with pytest.raises(ValueError):
        store.list_pages(limit=51)
    with pytest.raises(ValueError):
        store.list_pages(offset=-1)


def test_stats(db: Path) -> None:
    store = ReadOnlyStore(db)
    s = store.stats()
    assert s["page_count"] == 2
    assert s["domain"] == "stellaris.paradoxwikis.com"
    assert s["last_crawled_at"] == "2026-06-09 00:00:00"
