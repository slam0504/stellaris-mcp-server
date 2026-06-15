from __future__ import annotations

import gzip
from pathlib import Path

import pytest

from stellaris_mcp.golden import GOLDEN_PAGES
from stellaris_mcp.wiki_extract import extract_wiki
from golden_expectations import GOLDEN_CANARIES

FIXTURES = Path(__file__).parent / "fixtures"


def _load(name: str) -> str:
    return gzip.decompress((FIXTURES / f"{name}.html.gz").read_bytes()).decode("utf-8")


def _apply_aliases(columns: list[str], aliases: dict[str, str]) -> list[str]:
    return [aliases.get(c, c) for c in columns]


def _main_table(tables: list[dict], required: frozenset[str], aliases: dict[str, str]):
    """First table whose alias-mapped column set is a superset of required."""
    for t in tables:
        mapped = set(_apply_aliases(t["columns"], aliases))
        if required <= mapped:
            return t
    return None


def _page_for(name: str):
    return next(p for p in GOLDEN_PAGES if p.url.rsplit("/", 1)[-1].lower() == name)


@pytest.mark.parametrize("name", ["origin", "civics", "biological_traits"])
def test_fixture_has_main_table_with_required_columns(name: str) -> None:
    page = _page_for(name)
    res = extract_wiki(_load(name))
    main = _main_table(res.tables, page.required_columns, page.column_aliases)
    assert main is not None, f"{name}: no table with columns ⊇ {page.required_columns}"


@pytest.mark.parametrize("name", ["origin", "civics", "biological_traits"])
def test_key_columns_clear_nonempty_floor(name: str) -> None:
    """Calibration guard: key columns of the main table are >=0.8 non-empty,
    validating min_column_nonempty_ratio=0.8 against real captured pages."""
    page = _page_for(name)
    res = extract_wiki(_load(name))
    main = _main_table(res.tables, page.required_columns, page.column_aliases)
    assert main is not None
    mapped = _apply_aliases(main["columns"], page.column_aliases)
    rows = main["rows"]
    assert rows
    for key in page.key_columns:
        idx = mapped.index(key)
        actual_col = main["columns"][idx]
        nonempty = sum(1 for r in rows if str(r["cells"].get(actual_col, "")).strip())
        ratio = nonempty / len(rows)
        assert ratio >= 0.8, f"{name}.{key}: non-empty ratio {ratio:.2f} < 0.8"


@pytest.mark.parametrize("name", list(GOLDEN_CANARIES))
def test_canary_rows_pin_exact_values(name: str) -> None:
    spec = GOLDEN_CANARIES[name]
    res = extract_wiki(_load(name))
    first_col = spec["first_column"]
    for canary in spec["rows"]:
        mcol, mval = canary["match"]
        found = None
        for t in res.tables:
            if first_col not in t["columns"]:
                continue
            for r in t["rows"]:
                if mval.lower() in str(r["cells"].get(mcol, "")).lower():
                    found = r
                    break
            if found:
                break
        assert found is not None, f"{name}: no row matching {mcol}~{mval!r}"
        for col, substr in canary["expect"].items():
            cell = str(found["cells"].get(col, ""))
            assert substr.lower() in cell.lower(), (
                f"{name}/{mval}: {col!r} expected to contain {substr!r}, got {cell!r}"
            )
