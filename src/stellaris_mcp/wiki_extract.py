"""MediaWiki-aware extraction for Stellaris wiki HTML.

trafilatura drops rowspan/colspan values from nested wikitables. This module
instead expands each `table.wikitable` into a rectangular grid (replicating
spanned values), normalises headers and cell text, and emits both FTS-ready
text and structured per-row data.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from bs4 import BeautifulSoup, Tag

_REMOVE_SELECTORS = (
    ".navbox", ".toc", ".mw-editsection", ".reference", ".infobox",
    "style", "script", "nav", "footer",
)

# The Paradox wiki uses both `wikitable` and `mildtable` for data tables.
_DATA_TABLE_CLASSES = frozenset({"wikitable", "mildtable"})


def _is_data_table(tag: Tag) -> bool:
    return bool(_DATA_TABLE_CLASSES.intersection(tag.get("class", [])))


def _parent_data_table(tag: Tag) -> Tag | None:
    return tag.find_parent(lambda t: t is not tag and t.name == "table" and _is_data_table(t))


@dataclass
class ExtractResult:
    content: str          # flattened text for FTS (prose + table values)
    tables: list[dict]    # [{caption, columns, rows: [{section, cells}]}]


def _clean_text(text: str) -> str:
    return re.sub(r"\s+", " ", text).strip()


def _cell_text(cell: Tag) -> str:
    """Visible text of a cell, recovering values hidden in icons/links/lists.

    Mutates the cell in place (callers extract structured data before the tables
    are torn down for prose, so the mutation is harmless).
    """
    for node in cell.select("span.sortkey"):
        node.decompose()
    for node in cell.find_all(style=True):
        if "display:none" in node.get("style", "").replace(" ", ""):
            node.decompose()
    for br in cell.find_all("br"):
        br.replace_with(" ")
    for img in cell.find_all("img"):
        img.replace_with(img.get("alt") or img.get("title") or "")
    for li in cell.find_all("li"):
        li.append("; ")
    return _clean_text(cell.get_text(" "))


def _own_rows(table: Tag) -> list[Tag]:
    """<tr> belonging directly to this table (not to a nested table)."""
    return [tr for tr in table.find_all("tr") if tr.find_parent("table") is table]


def _own_cells(tr: Tag, table: Tag) -> list[Tag]:
    return [
        c for c in tr.find_all(["td", "th"])
        if c.find_parent("tr") is tr and c.find_parent("table") is table
    ]


def _expand_grid(table: Tag) -> tuple[list[list[tuple[str, bool]]], list[int]]:
    """Rectangular grid of (text, is_header) plus each row's original cell count.

    The original cell count lets us tell a section divider (a single cell spanning
    the full width) from a real header row that happens to repeat a label.
    """
    grid: list[dict[int, tuple[str, bool]]] = []
    origin_counts: list[int] = []
    active: dict[int, tuple[str, bool, int]] = {}
    for tr in _own_rows(table):
        rowmap: dict[int, tuple[str, bool]] = {}
        for col, (text, is_h, rem) in list(active.items()):
            rowmap[col] = (text, is_h)
            if rem - 1 <= 0:
                del active[col]
            else:
                active[col] = (text, is_h, rem - 1)
        col = 0
        own = _own_cells(tr, table)
        for cell in own:
            while col in rowmap:
                col += 1
            text = _cell_text(cell)
            is_h = cell.name == "th"
            colspan = max(1, int(cell.get("colspan", 1) or 1))
            rowspan = max(1, int(cell.get("rowspan", 1) or 1))
            for k in range(colspan):
                rowmap[col + k] = (text, is_h)
                if rowspan > 1:
                    active[col + k] = (text, is_h, rowspan - 1)
            col += colspan
        grid.append(rowmap)
        origin_counts.append(len(own))

    ncols = max((max(rm) + 1 for rm in grid if rm), default=0)
    rect = [[rm.get(i, ("", False)) for i in range(ncols)] for rm in grid]
    return rect, origin_counts


def _all_header(row: list[tuple[str, bool]]) -> bool:
    return bool(row) and all(is_h for _, is_h in row)


def _is_section_row(row: list[tuple[str, bool]], origin_cells: int) -> bool:
    """A full-width all-header row from a single spanning cell = a section label."""
    return _all_header(row) and len(row) > 1 and origin_cells == 1


def _normalize_columns(header_rows: list[list[tuple[str, bool]]], ncols: int) -> list[str]:
    columns: list[str] = []
    seen: dict[str, int] = {}
    for i in range(ncols):
        parts: list[str] = []
        for hr in header_rows:
            txt = hr[i][0] if i < len(hr) else ""
            if txt and (not parts or parts[-1] != txt):  # drop empties, fold dups
                parts.append(txt)
        name = " / ".join(parts) or f"col_{i}"
        if name in seen:
            seen[name] += 1
            name = f"{name}_{seen[name]}"
        else:
            seen[name] = 1
        columns.append(name)
    return columns


def _extract_table(table: Tag) -> dict:
    grid, origin_counts = _expand_grid(table)
    ncols = len(grid[0]) if grid else 0

    header_rows: list[list[tuple[str, bool]]] = []
    i = 0
    while (i < len(grid) and _all_header(grid[i])
           and not _is_section_row(grid[i], origin_counts[i])):
        header_rows.append(grid[i])
        i += 1
    columns = _normalize_columns(header_rows, ncols)

    caption_tag = table.find("caption")
    caption = _clean_text(caption_tag.get_text(" ")) if caption_tag else None

    rows: list[dict] = []
    section: str | None = None
    for row in grid[i:]:
        if _all_header(row):  # repeated header / divider -> section label
            label = next((t for t, _ in row if t), None)
            section = label
            continue
        cells = {columns[c]: row[c][0] for c in range(ncols)}
        rows.append({"section": section, "cells": cells})

    return {"caption": caption, "columns": columns, "rows": rows}


def _main_container(soup: BeautifulSoup) -> Tag:
    el = soup.select_one("#mw-content-text .mw-parser-output")
    if el is not None:
        return el
    el = soup.find("main")
    if el is not None:
        return el
    return soup.body or soup


def extract_wiki(html: str) -> ExtractResult:
    soup = BeautifulSoup(html, "lxml")
    main = _main_container(soup)
    for sel in _REMOVE_SELECTORS:
        for node in main.select(sel):
            node.decompose()

    tables: list[dict] = []
    for tbl in main.find_all("table"):
        if not _is_data_table(tbl):
            continue
        if _parent_data_table(tbl) is not None:
            continue  # nested: its text folds into the parent cell
        tables.append(_extract_table(tbl))

    # Prose: main text with all tables removed, then re-append flattened table
    # values so FTS content carries the (rowspan/colspan-corrected) cell text.
    for tbl in main.find_all("table"):
        tbl.decompose()
    parts: list[str] = []
    prose = _clean_text(main.get_text(" "))
    if prose:
        parts.append(prose)
    for t in tables:
        if t["columns"]:
            parts.append(" ".join(t["columns"]))
        for row in t["rows"]:
            if row["section"]:
                parts.append(row["section"])
            values = " ".join(str(v) for v in row["cells"].values() if v)
            if values:
                parts.append(values)
    return ExtractResult(content="\n".join(parts), tables=tables)
