from __future__ import annotations

import gzip
import importlib.util
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

import pytest

import scripts.refresh_crawl as rc

ROOT = "https://stellaris.paradoxwikis.com/Stellaris_Wiki"
ORIGIN_URL = "https://stellaris.paradoxwikis.com/Origin"


def _make_source(
    path: Path,
    pages: list[tuple],
    *,
    include_raw_html: bool = True,
    root: str = ROOT,
) -> None:
    """pages: (url, http_status, raw_html_bytes_or_None)."""
    conn = sqlite3.connect(path)
    raw_col = ", raw_html BLOB" if include_raw_html else ""
    conn.executescript(
        f"""
        CREATE TABLE sites (
            id INTEGER PRIMARY KEY,
            root_url TEXT NOT NULL UNIQUE,
            domain TEXT,
            last_crawled_at TEXT
        );
        CREATE TABLE pages (
            id INTEGER PRIMARY KEY,
            site_id INTEGER,
            url TEXT,
            title TEXT,
            content TEXT,
            http_status INTEGER,
            fetched_at TEXT{raw_col}
        );
        """
    )
    conn.execute(
        "INSERT INTO sites(root_url, domain, last_crawled_at) VALUES (?,?,?)",
        (root, "stellaris.paradoxwikis.com", "2026-06-16T00:00:00Z"),
    )
    sid = conn.execute("SELECT id FROM sites WHERE root_url=?", (root,)).fetchone()[0]
    for url, status, raw in pages:
        if include_raw_html:
            conn.execute(
                "INSERT INTO pages(site_id,url,title,content,http_status,raw_html) "
                "VALUES (?,?,?,?,?,?)",
                (sid, url, url, "", status, raw),
            )
        else:
            conn.execute(
                "INSERT INTO pages(site_id,url,title,content,http_status) VALUES (?,?,?,?,?)",
                (sid, url, url, "", status),
            )
    conn.commit()
    conn.close()


def _gz(text: str) -> bytes:
    return gzip.compress(text.encode("utf-8"))


# ── pick_fresh_crawl_db ───────────────────────────────────────────────────────


def test_pick_fresh_crawl_db_returns_timestamped_path(tmp_path: Path) -> None:
    now = datetime(2026, 6, 16, 9, 30, 0, tzinfo=timezone.utc)
    path = rc.pick_fresh_crawl_db(tmp_path, now=now)
    assert path == tmp_path / "_crawl_source.20260616T093000Z.db"
    assert not path.exists()


def test_pick_fresh_crawl_db_raises_if_exists(tmp_path: Path) -> None:
    now = datetime(2026, 6, 16, 9, 30, 0, tzinfo=timezone.utc)
    existing = tmp_path / "_crawl_source.20260616T093000Z.db"
    existing.write_bytes(b"stale")
    with pytest.raises(FileExistsError):
        rc.pick_fresh_crawl_db(tmp_path, now=now)


# ── build_crawl_argv / run_crawl ──────────────────────────────────────────────


def test_build_crawl_argv_overrides_cli_defaults(tmp_path: Path) -> None:
    argv = rc.build_crawl_argv(tmp_path / "x.db")
    # Module invocation on the current interpreter (no PATH dependency).
    assert argv[:3] == [rc.sys.executable, "-m", "web_search_mcp.crawl_cli"]
    assert "--db" in argv and str(tmp_path / "x.db") in argv
    # Defaults (max_pages=200/max_depth=3) are too small; must be overridden.
    assert argv[argv.index("--max-pages") + 1] == "2000"
    assert argv[argv.index("--max-depth") + 1] == "6"
    assert argv[argv.index("--delay") + 1] == "15.0"
    assert argv[argv.index("--url") + 1] == rc.CRAWL_URL


def test_run_crawl_invokes_runner_with_explicit_db(tmp_path: Path) -> None:
    seen = {}

    def fake_runner(argv):
        seen["argv"] = argv
        return type("R", (), {"returncode": 0})()

    rc.run_crawl(tmp_path / "fresh.db", runner=fake_runner)
    assert str(tmp_path / "fresh.db") in seen["argv"]


def test_run_crawl_raises_on_nonzero(tmp_path: Path) -> None:
    def fake_runner(argv):
        return type("R", (), {"returncode": 3})()

    with pytest.raises(rc.RefreshError):
        rc.run_crawl(tmp_path / "fresh.db", runner=fake_runner)


# ── measure_source ────────────────────────────────────────────────────────────


def test_measure_source_counts_eligible_and_rawhtml(tmp_path: Path) -> None:
    src = tmp_path / "src.db"
    _make_source(
        src,
        [
            (ORIGIN_URL, 200, _gz("<html>Storm Chasers origin</html>")),
            ("https://stellaris.paradoxwikis.com/Civics", 200, _gz("<html>x</html>")),
            ("https://stellaris.paradoxwikis.com/Special:Foo", 200, _gz("<html>x</html>")),  # excluded ns
            ("https://stellaris.paradoxwikis.com/Broken", 404, _gz("<html>x</html>")),  # non-200
            ("https://stellaris.paradoxwikis.com/NoHtml", 200, None),  # eligible but empty raw_html
        ],
    )
    m = rc.measure_source(src)
    assert m.source_count == 5
    assert m.eligible_total == 3  # Origin, Civics, NoHtml
    assert m.rawhtml_nonempty == 2
    assert m.rawhtml_ratio == pytest.approx(2 / 3)
    assert m.spot_check_present is True


def test_measure_source_spot_check_absent_when_token_missing(tmp_path: Path) -> None:
    src = tmp_path / "src.db"
    _make_source(src, [(ORIGIN_URL, 200, _gz("<html>no token here</html>"))])
    m = rc.measure_source(src)
    assert m.spot_check_present is False


def test_measure_source_legacy_no_rawhtml_column(tmp_path: Path) -> None:
    src = tmp_path / "src.db"
    _make_source(src, [(ORIGIN_URL, 200, None)], include_raw_html=False)
    m = rc.measure_source(src)
    assert m.eligible_total == 1
    assert m.rawhtml_ratio == 0.0
    assert m.spot_check_present is False


def test_measure_source_raises_without_canonical_site(tmp_path: Path) -> None:
    src = tmp_path / "src.db"
    _make_source(src, [(ORIGIN_URL, 200, _gz("x"))], root="https://other.example/Wiki")
    with pytest.raises(rc.RefreshError):
        rc.measure_source(src)


# ── evaluate_crawl ────────────────────────────────────────────────────────────


def _measurement(eligible: int, ratio: float, spot: bool = True) -> rc.SourceMeasurement:
    nonempty = round(eligible * ratio)
    return rc.SourceMeasurement(
        source_count=eligible,
        eligible_total=eligible,
        rawhtml_nonempty=nonempty,
        rawhtml_ratio=ratio,
        spot_check_present=spot,
    )


def test_evaluate_crawl_passes_healthy(tmp_path: Path) -> None:
    res = rc.evaluate_crawl(_measurement(1480, 0.99), live_count=1480)
    assert res.passed is True
    assert res.failures == []


def test_evaluate_crawl_fails_lower_bound() -> None:
    res = rc.evaluate_crawl(_measurement(1000, 0.99), live_count=1480)  # < 0.9*1480=1332
    assert res.passed is False
    assert any("truncated" in f for f in res.failures)


def test_evaluate_crawl_fails_rawhtml_ratio() -> None:
    res = rc.evaluate_crawl(_measurement(1480, 0.80), live_count=1480)
    assert res.passed is False
    assert any("raw_html non-empty ratio" in f for f in res.failures)


def test_evaluate_crawl_fails_spot_check() -> None:
    res = rc.evaluate_crawl(_measurement(1480, 0.99, spot=False), live_count=1480)
    assert res.passed is False
    assert any("spot check" in f for f in res.failures)


def test_evaluate_crawl_upper_bound_is_advisory_only() -> None:
    res = rc.evaluate_crawl(_measurement(3000, 0.99), live_count=1480)  # > 1.5*1480
    assert res.passed is True  # advisory, not a hard gate
    assert any("surge" in a for a in res.advisories)


def test_evaluate_crawl_no_baseline_skips_lower_bound() -> None:
    res = rc.evaluate_crawl(_measurement(50, 0.99), live_count=0)
    assert res.passed is True
    assert any("no live canonical baseline" in a for a in res.advisories)


# ── assert_raw_html_capability (env-guarded) ──────────────────────────────────


def test_preflight_raises_when_websearch_missing() -> None:
    if importlib.util.find_spec("web_search_mcp") is not None:
        pytest.skip("web_search_mcp installed; missing-import branch not exercised here")
    with pytest.raises(rc.RefreshError, match="not importable"):
        rc.assert_raw_html_capability()


def test_preflight_passes_when_websearch_present() -> None:
    if importlib.util.find_spec("web_search_mcp") is None:
        pytest.skip("web_search_mcp not installed in this env")
    rc.assert_raw_html_capability()  # should not raise
