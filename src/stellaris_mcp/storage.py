from __future__ import annotations

import sqlite3
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

from stellaris_mcp.config import CANONICAL_ROOT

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
        phrase = '"' + query.replace('"', '""') + '"'
        sql = """
            SELECT p.url   AS url,
                   p.title AS title,
                   snippet(pages_fts, 2, '[', ']', '…', 16) AS snippet,
                   bm25(pages_fts) AS score
              FROM pages_fts
              JOIN pages p ON p.id = pages_fts.rowid
              JOIN sites s ON s.id = p.site_id
             WHERE pages_fts MATCH ?
               AND s.root_url = ?
             ORDER BY bm25(pages_fts)
             LIMIT ?
        """
        with self._connect() as conn:
            rows = conn.execute(sql, (phrase, CANONICAL_ROOT, limit)).fetchall()
            return [dict(r) for r in rows]

    def get_page(self, title_or_url: str) -> dict:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT p.url, p.title, p.content FROM pages p "
                "JOIN sites s ON s.id = p.site_id "
                "WHERE p.url = ? AND s.root_url = ?",
                (title_or_url, CANONICAL_ROOT),
            ).fetchone()
            if row is not None:
                return {
                    "match": "url",
                    "url": row["url"],
                    "title": row["title"],
                    "content": row["content"],
                }
            rows = conn.execute(
                "SELECT p.url, p.title, p.content FROM pages p "
                "JOIN sites s ON s.id = p.site_id "
                "WHERE p.title = ? AND s.root_url = ?",
                (title_or_url, CANONICAL_ROOT),
            ).fetchall()
        if len(rows) == 1:
            r = rows[0]
            return {
                "match": "title",
                "url": r["url"],
                "title": r["title"],
                "content": r["content"],
            }
        if len(rows) > 1:
            return {"match": "ambiguous", "candidates": [r["url"] for r in rows]}
        return {"match": "none"}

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
            site = conn.execute(
                "SELECT domain, last_crawled_at FROM sites WHERE root_url = ?",
                (CANONICAL_ROOT,),
            ).fetchone()
        return {
            "page_count": int(page_count),
            "domain": site["domain"] if site else None,
            "last_crawled_at": site["last_crawled_at"] if site else None,
        }
