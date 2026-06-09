from __future__ import annotations

import os
from pathlib import Path

DOMAIN = "stellaris.paradoxwikis.com"
CANONICAL_ROOT = "https://stellaris.paradoxwikis.com/Stellaris_Wiki"


def default_db_path() -> Path:
    """Absolute path to the local query DB, independent of CWD.

    Override with STELLARIS_MCP_DB. Otherwise derived from this file's location
    (src/stellaris_mcp/config.py -> repo root -> data/stellaris.db).
    """
    override = os.environ.get("STELLARIS_MCP_DB")
    if override:
        return Path(override).expanduser().resolve()
    return Path(__file__).resolve().parents[2] / "data" / "stellaris.db"
