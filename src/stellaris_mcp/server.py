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
        """Full-text search Stellaris wiki pages.

        Returns url/title/snippet/score/coverage. Multi-word queries match pages
        containing any token (OR); results are ordered by coverage (number of
        distinct query tokens matched) first, then bm25 score — so `score` alone
        is no longer the sole ordering key."""
        return store.search(query, limit)

    @mcp.tool()
    def get_page(title_or_url: str) -> dict:
        """Fetch a page by exact URL, or by exact unique title.

        On a match returns match/url/title/content/fetched_at/tables/tables_error,
        where `tables` is the structured (rowspan/colspan-aware) table data (a list,
        empty if none) and `tables_error` is null unless the stored structure failed
        validation. Ambiguous titles return candidate URLs; no match returns
        {"match": "none"}."""
        return store.get_page(title_or_url)

    @mcp.tool()
    def list_pages(limit: int = 50, offset: int = 0) -> list[dict]:
        """List indexed pages (url/title) ordered by title."""
        return store.list_pages(limit, offset)

    @mcp.tool()
    def stats() -> dict:
        """Index stats: page_count, pages_with_structured, domain, last_crawled_at."""
        return store.stats()

    return mcp


def main() -> None:
    build_server().run()
