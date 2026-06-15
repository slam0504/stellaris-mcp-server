from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest

from stellaris_mcp.config import CANONICAL_ROOT, DOMAIN
from stellaris_mcp.server import build_server
from stellaris_mcp.storage import SCHEMA


def _call_tool_json(server, name: str, args: dict):
    """Invoke a FastMCP tool and decode the JSON payload it returns."""
    import asyncio

    result = asyncio.run(server.call_tool(name, args))
    content = result[0] if isinstance(result, (list, tuple)) else result
    if isinstance(content, (list, tuple)):
        content = content[0]
    return json.loads(content.text)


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


def test_get_page_tool_exposes_new_fields(tmp_path: Path) -> None:
    db = tmp_path / "stellaris.db"
    _make_db(db)
    server = build_server(db)
    page = _call_tool_json(server, "get_page", {"title_or_url": "Empire"})
    assert page["match"] == "title"
    # New stable schema fields surface at the MCP tool boundary, not just storage.
    assert page["tables"] == []
    assert page["tables_error"] is None
    assert "fetched_at" in page


def test_stats_tool_exposes_pages_with_structured(tmp_path: Path) -> None:
    db = tmp_path / "stellaris.db"
    _make_db(db)
    server = build_server(db)
    stats = _call_tool_json(server, "stats", {})
    assert stats["pages_with_structured"] == 0
    assert stats["page_count"] == 1
