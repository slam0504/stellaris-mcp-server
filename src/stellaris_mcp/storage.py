from __future__ import annotations

import json
import re
import sqlite3
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

from stellaris_mcp.config import CANONICAL_ROOT

_TOKEN_RE = re.compile(r"\w+", re.UNICODE)
MAX_QUERY_TOKENS = 32


def _tokenize(query: str) -> list[str]:
    """Casefolded, de-duplicated word tokens (order preserved), capped to a limit.

    Punctuation-only input yields no tokens. The cap avoids hitting SQLite FTS5
    expression/parser limits when the OR-expansion grows large.
    """
    seen: set[str] = set()
    tokens: list[str] = []
    for m in _TOKEN_RE.findall(query):
        tok = m.casefold()
        if tok not in seen:
            seen.add(tok)
            tokens.append(tok)
        if len(tokens) >= MAX_QUERY_TOKENS:
            break
    return tokens

SCHEMA = """
CREATE TABLE IF NOT EXISTS sites (
    id              INTEGER PRIMARY KEY,
    root_url        TEXT NOT NULL,
    domain          TEXT NOT NULL,
    created_at      TEXT NOT NULL DEFAULT (datetime('now')),
    last_crawled_at TEXT,
    UNIQUE(root_url)
);

CREATE TABLE IF NOT EXISTS pages (
    id           INTEGER PRIMARY KEY,
    site_id      INTEGER NOT NULL REFERENCES sites(id) ON DELETE CASCADE,
    url          TEXT NOT NULL,
    title        TEXT,
    content      TEXT,
    http_status  INTEGER,
    fetched_at   TEXT NOT NULL DEFAULT (datetime('now')),
    UNIQUE(site_id, url)
);

CREATE INDEX IF NOT EXISTS idx_pages_site ON pages(site_id);

CREATE VIRTUAL TABLE IF NOT EXISTS pages_fts USING fts5(
    url, title, content,
    content='pages', content_rowid='id',
    tokenize='trigram'
);

CREATE TRIGGER IF NOT EXISTS pages_ai AFTER INSERT ON pages BEGIN
  INSERT INTO pages_fts(rowid, url, title, content)
  VALUES (new.id, new.url, new.title, new.content);
END;

CREATE TRIGGER IF NOT EXISTS pages_ad AFTER DELETE ON pages BEGIN
  INSERT INTO pages_fts(pages_fts, rowid, url, title, content)
  VALUES ('delete', old.id, old.url, old.title, old.content);
END;

CREATE TRIGGER IF NOT EXISTS pages_au AFTER UPDATE ON pages BEGIN
  INSERT INTO pages_fts(pages_fts, rowid, url, title, content)
  VALUES ('delete', old.id, old.url, old.title, old.content);
  INSERT INTO pages_fts(rowid, url, title, content)
  VALUES (new.id, new.url, new.title, new.content);
END;
"""

MAX_LIMIT = 50


def _has_column(conn: sqlite3.Connection, table: str, column: str) -> bool:
    return any(row[1] == column for row in conn.execute(f"PRAGMA table_info({table})"))


def _parse_tables_json(raw: str | None) -> tuple[list, dict | None]:
    """Parse + validate stored tables_json.

    Returns (tables, error). On any failure `tables` is `[]` and `error` is a
    `{code, detail}` dict with a code from the fixed set:
    MALFORMED_JSON / NOT_A_LIST / INVALID_TABLE_SCHEMA / INVALID_ROW_SCHEMA.
    """
    if raw is None or raw == "":
        return [], None
    try:
        data = json.loads(raw)
    except (ValueError, TypeError) as exc:
        return [], {"code": "MALFORMED_JSON", "detail": str(exc)}
    if not isinstance(data, list):
        return [], {"code": "NOT_A_LIST", "detail": f"top-level is {type(data).__name__}"}
    for t in data:
        if not (isinstance(t, dict) and "caption" in t
                and isinstance(t.get("columns"), list) and isinstance(t.get("rows"), list)):
            return [], {"code": "INVALID_TABLE_SCHEMA", "detail": "table missing caption/columns/rows"}
        columns = set(t["columns"])
        for row in t["rows"]:
            cells = row.get("cells") if isinstance(row, dict) else None
            if not (isinstance(row, dict) and "section" in row and isinstance(cells, dict)):
                return [], {"code": "INVALID_ROW_SCHEMA", "detail": "row missing section/cells"}
            if not set(cells).issubset(columns):
                return [], {"code": "INVALID_ROW_SCHEMA", "detail": "cells keys not subset of columns"}
    return data, None


def _validate_limit(limit: int) -> None:
    if not isinstance(limit, int) or isinstance(limit, bool):
        raise ValueError("limit must be an integer")
    if limit < 1 or limit > MAX_LIMIT:
        raise ValueError(f"limit must be between 1 and {MAX_LIMIT}")


def _validate_offset(offset: int) -> None:
    if not isinstance(offset, int) or isinstance(offset, bool):
        raise ValueError("offset must be an integer")
    if offset < 0:
        raise ValueError("offset must be >= 0")


class ReadOnlyStore:
    """Read-only query layer over data/stellaris.db.

    Opens the DB in SQLite read-only URI mode. Validates schema at construction
    so a missing or malformed DB fails fast instead of creating an empty file.
    Each query opens its own short-lived read-only connection.
    """

    def __init__(self, db_path: Path) -> None:
        self.db_path = Path(db_path)
        self._uri = self.db_path.resolve().as_uri() + "?mode=ro"
        # Fail fast: open + validate schema, then close.
        with self._connect() as conn:
            names = {
                row[0]
                for row in conn.execute(
                    "SELECT name FROM sqlite_master "
                    "WHERE name IN ('pages','sites','pages_fts')"
                )
            }
        missing = {"pages", "sites", "pages_fts"} - names
        if missing:
            raise RuntimeError(f"DB at {self.db_path} missing tables: {sorted(missing)}")

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(self._uri, uri=True)
        conn.row_factory = sqlite3.Row
        try:
            yield conn
        finally:
            conn.close()

    def search(self, query: str, limit: int = 10) -> list[dict]:
        _validate_limit(limit)
        tokens = _tokenize(query)
        if not tokens:
            return []
        match = " OR ".join('"' + tok.replace('"', '""') + '"' for tok in tokens)
        # No SQL LIMIT: fetch all OR candidates so the coverage-first re-rank below
        # can see every match before slicing. Safe at this corpus size (~1.5k pages).
        sql = """
            SELECT p.url     AS url,
                   p.title   AS title,
                   p.content AS content,
                   snippet(pages_fts, 2, '[', ']', '…', 16) AS snippet,
                   bm25(pages_fts) AS score
              FROM pages_fts
              JOIN pages p ON p.id = pages_fts.rowid
              JOIN sites s ON s.id = p.site_id
             WHERE pages_fts MATCH ?
               AND s.root_url = ?
        """
        with self._connect() as conn:
            rows = conn.execute(sql, (match, CANONICAL_ROOT)).fetchall()

        results: list[dict] = []
        for r in rows:
            haystack = ((r["title"] or "") + " " + (r["content"] or "")).casefold()
            coverage = sum(1 for tok in tokens if tok in haystack)
            results.append(
                {
                    "url": r["url"],
                    "title": r["title"],
                    "snippet": r["snippet"],
                    "score": r["score"],
                    "coverage": coverage,
                }
            )
        # Coverage first (more distinct query tokens), then bm25 (smaller = better),
        # then url for a stable tie-break.
        results.sort(key=lambda h: (-h["coverage"], h["score"], h["url"]))
        return results[:limit]

    def get_page(self, title_or_url: str) -> dict:
        with self._connect() as conn:
            # Per-connection capability detection so an os.replace() hot-swap to a
            # newer schema is picked up on the next query without restarting.
            has_tables = _has_column(conn, "pages", "tables_json")
            tables_sel = ", p.tables_json AS tables_json" if has_tables else ""
            base = (
                f"SELECT p.url, p.title, p.content, p.fetched_at{tables_sel} FROM pages p "
                "JOIN sites s ON s.id = p.site_id "
            )
            row = conn.execute(
                base + "WHERE p.url = ? AND s.root_url = ?",
                (title_or_url, CANONICAL_ROOT),
            ).fetchone()
            if row is not None:
                return self._page_result("url", row, has_tables)
            rows = conn.execute(
                base + "WHERE p.title = ? AND s.root_url = ?",
                (title_or_url, CANONICAL_ROOT),
            ).fetchall()
        if len(rows) == 1:
            return self._page_result("title", rows[0], has_tables)
        if len(rows) > 1:
            return {"match": "ambiguous", "candidates": [r["url"] for r in rows]}
        return {"match": "none"}

    @staticmethod
    def _page_result(match: str, row: sqlite3.Row, has_tables: bool) -> dict:
        raw = row["tables_json"] if has_tables else None
        tables, error = _parse_tables_json(raw)
        return {
            "match": match,
            "url": row["url"],
            "title": row["title"],
            "content": row["content"],
            "fetched_at": row["fetched_at"],
            "tables": tables,
            "tables_error": error,
        }

    def list_pages(self, limit: int = 50, offset: int = 0) -> list[dict]:
        _validate_limit(limit)
        _validate_offset(offset)
        sql = (
            "SELECT p.url, p.title FROM pages p "
            "JOIN sites s ON s.id = p.site_id "
            "WHERE s.root_url = ? "
            "ORDER BY p.title LIMIT ? OFFSET ?"
        )
        with self._connect() as conn:
            rows = conn.execute(sql, (CANONICAL_ROOT, limit, offset)).fetchall()
            return [dict(r) for r in rows]

    def stats(self) -> dict:
        with self._connect() as conn:
            page_count = conn.execute(
                "SELECT COUNT(*) FROM pages p "
                "JOIN sites s ON s.id = p.site_id "
                "WHERE s.root_url = ?",
                (CANONICAL_ROOT,),
            ).fetchone()[0]
            if _has_column(conn, "pages", "tables_json"):
                pages_with_structured = conn.execute(
                    "SELECT COUNT(*) FROM pages p "
                    "JOIN sites s ON s.id = p.site_id "
                    "WHERE s.root_url = ? "
                    "  AND p.tables_json IS NOT NULL AND p.tables_json <> ''",
                    (CANONICAL_ROOT,),
                ).fetchone()[0]
            else:
                pages_with_structured = 0
            site = conn.execute(
                "SELECT domain, last_crawled_at FROM sites WHERE root_url = ?",
                (CANONICAL_ROOT,),
            ).fetchone()
        return {
            "page_count": int(page_count),
            "pages_with_structured": int(pages_with_structured),
            "domain": site["domain"] if site else None,
            "last_crawled_at": site["last_crawled_at"] if site else None,
        }
