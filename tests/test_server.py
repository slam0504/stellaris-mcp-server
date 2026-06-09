from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from stellaris_mcp.config import CANONICAL_ROOT, DOMAIN
from stellaris_mcp.server import build_server
from stellaris_mcp.storage import SCHEMA


def _make_db(path: Path) -> None:
    conn = sqlite3.connect(path)
    conn.executescript(SCHEMA)
    conn.execute(
        "INSERT INTO sites(root_url, domain, last_crawled_at) VALUES (?,?,?)",
        (CANONICAL_ROOT, DOMAIN, "2026-06-09 00:00:00"),
    )
    sid = conn.execute("SELECT id FROM sites WHERE root_url=?", (CANONICAL_ROOT,)).fetchone()[0]
    conn.execute(
        "INSERT INTO pages(site_id,url,title,content,http_status) VALUES (?,?,?,?,200)",
        (sid, "https://stellaris.paradoxwikis.com/Empire", "Empire", "empire content"),
    )
    conn.commit()
    conn.close()


def test_build_server_fails_when_db_missing(tmp_path: Path) -> None:
    with pytest.raises(Exception):
        build_server(tmp_path / "missing.db")


def test_build_server_constructs_with_valid_db(tmp_path: Path) -> None:
    db = tmp_path / "stellaris.db"
    _make_db(db)
    server = build_server(db)
    assert server is not None  # FastMCP instance created without error
