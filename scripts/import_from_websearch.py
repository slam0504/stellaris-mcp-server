from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from stellaris_mcp.importer import import_snapshot  # noqa: E402

REPO_ROOT = Path(__file__).resolve().parents[1]
SOURCE_DB = REPO_ROOT / "data" / "_crawl_source.db"
TARGET_DB = REPO_ROOT / "data" / "stellaris.db"


def main() -> None:
    if not SOURCE_DB.exists():
        raise SystemExit(f"source DB not found: {SOURCE_DB}")
    counts = import_snapshot(SOURCE_DB, TARGET_DB)
    print(f"source_count   = {counts['source_count']}")
    print(f"filtered_count = {counts['filtered_count']}")
    print(f"imported_count = {counts['imported_count']}")
    print(f"deleted_count  = {counts['deleted_count']}")
    print(f"target DB      = {TARGET_DB}")


if __name__ == "__main__":
    main()
