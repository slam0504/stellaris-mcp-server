from __future__ import annotations

import sqlite3
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlparse

from stellaris_mcp.config import CANONICAL_ROOT, DOMAIN
from stellaris_mcp.storage import SCHEMA

EXCLUDED_NAMESPACES = frozenset(
    {
        "special", "talk", "user", "user_talk",
        "project", "project_talk", "file", "file_talk",
        "mediawiki", "mediawiki_talk", "template", "template_talk",
        "help", "help_talk", "category", "category_talk",
        "module", "module_talk", "property", "property_talk",
        "stellaris_wiki", "stellaris_wiki_talk",
    }
)
EXCLUDED_QUERY_KEYS = frozenset({"action", "oldid", "diff"})


def page_namespace(url: str) -> str | None:
    """Return the lowercased MediaWiki namespace of a page URL, or None.

    Uses urlparse (no string `contains`). Handles /index.php?title=... and
    percent-encoded paths. The namespace is the prefix before the first ':'
    in the page name, after percent-decoding.
    """
    parts = urlparse(url)
    path = parts.path or ""
    if path.rsplit("/", 1)[-1].lower() == "index.php":
        qs = parse_qs(parts.query)
        name = qs.get("title", [""])[0]
    else:
        name = path.lstrip("/").split("/", 1)[0]
    name = unquote(name)
    if ":" in name:
        return name.split(":", 1)[0].lower()
    return None


def _has_excluded_query(url: str) -> bool:
    keys = {k.lower() for k in parse_qs(urlparse(url).query, keep_blank_values=True)}
    return bool(keys & EXCLUDED_QUERY_KEYS)


def is_qualifying(url: str, content: str | None, http_status: int | None) -> bool:
    if http_status != 200:
        return False
    if content is None or not content.strip():
        return False
    if page_namespace(url) in EXCLUDED_NAMESPACES:
        return False
    if _has_excluded_query(url):
        return False
    return True
