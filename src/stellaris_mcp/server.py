from __future__ import annotations

from pathlib import Path

from mcp.server.fastmcp import FastMCP

from stellaris_mcp.config import default_db_path
from stellaris_mcp.storage import ReadOnlyStore


def build_server(db_path: Path | None = None) -> FastMCP:
    store = ReadOnlyStore(db_path or default_db_path())  # fails fast if DB missing
    mcp = FastMCP("stellaris-mcp")

    @mcp.tool()
    def search(query: str, limit: int = 10) -> list[dict]:
        """Full-text search Stellaris wiki pages. Returns url/title/snippet/score."""
        return store.search(query, limit)

    @mcp.tool()
    def get_page(title_or_url: str) -> dict:
        """Fetch a page by exact URL, or by exact unique title. Ambiguous titles
        return candidate URLs; no match returns {"match": "none"}."""
        return store.get_page(title_or_url)

    @mcp.tool()
    def list_pages(limit: int = 50, offset: int = 0) -> list[dict]:
        """List indexed pages (url/title) ordered by title."""
        return store.list_pages(limit, offset)

    @mcp.tool()
    def stats() -> dict:
        """Index stats: page_count, domain, last_crawled_at."""
        return store.stats()

    return mcp


def main() -> None:
    build_server().run()
