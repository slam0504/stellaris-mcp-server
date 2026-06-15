from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from stellaris_mcp.importer import publish_snapshot  # noqa: E402

REPO_ROOT = Path(__file__).resolve().parents[1]
SOURCE_DB = REPO_ROOT / "data" / "_crawl_source.db"
TARGET_DB = REPO_ROOT / "data" / "stellaris.db"

_MAX_SW_EXAMPLES = 10


def main() -> None:
    if not SOURCE_DB.exists():
        raise SystemExit(f"source DB not found: {SOURCE_DB}")

    result = publish_snapshot(SOURCE_DB, TARGET_DB)
    m = result.metrics

    print(f"replaced  = {result.replaced}")
    print(f"mode      = {result.mode}")
    print()

    # Key counts
    print(f"source_count     = {m['source_count']}")
    print(f"filtered_count   = {m['filtered_count']}")
    print(f"eligible_total   = {m['eligible_total']}")
    print(f"imported_count   = {m['imported_count']}")
    print(f"deleted_count    = {m['deleted_count']}")
    print()

    # Ratios and structured stats
    print(f"rawhtml_ratio    = {m['rawhtml_ratio']:.3f}")
    print(f"structured_count = {m['structured_count']}")
    print(f"fallback_count   = {m['fallback_count']}")
    print(f"warned_pages     = {m['warned_pages']}")

    # Structural warnings (capped)
    sw: list[dict] = m.get("structural_warnings", [])
    if sw:
        print()
        print(f"structural_warnings: {len(sw)} page(s) (showing first {_MAX_SW_EXAMPLES})")
        for entry in sw[:_MAX_SW_EXAMPLES]:
            print(f"  {entry['url']}: {entry['reason']}")

    print()

    if not result.replaced:
        print("PUBLISH REJECTED — failure(s):")
        for f in result.failures:
            print(f"  {f.code.value}: {f.detail}")
        raise SystemExit(1)

    print(f"target DB = {TARGET_DB}")


if __name__ == "__main__":
    main()
