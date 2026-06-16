from __future__ import annotations

import gzip
from pathlib import Path

from stellaris_mcp.wiki_extract import extract_wiki

_FIXTURES = Path(__file__).parent / "fixtures"


def _load_fixture(name: str) -> str:
    return gzip.decompress((_FIXTURES / name).read_bytes()).decode("utf-8")


def _wrap(table_html: str, prose: str = "") -> str:
    return f"""<html><body>
      <div id="mw-content-text"><div class="mw-parser-output">
        <p>{prose}</p>
        {table_html}
      </div></div>
    </body></html>"""


def test_simple_table_columns_and_rows() -> None:
    html = _wrap(
        """<table class="wikitable">
          <tr><th>Origin</th><th>Effects</th><th>Spawn weight</th></tr>
          <tr><td>Prosperous Unification</td><td>+Pops</td><td>100</td></tr>
        </table>"""
    )
    res = extract_wiki(html)
    assert len(res.tables) == 1
    t = res.tables[0]
    assert t["columns"] == ["Origin", "Effects", "Spawn weight"]
    assert t["rows"][0]["cells"] == {
        "Origin": "Prosperous Unification",
        "Effects": "+Pops",
        "Spawn weight": "100",
    }


def test_rowspan_value_is_replicated() -> None:
    html = _wrap(
        """<table class="wikitable">
          <tr><th>Group</th><th>Name</th></tr>
          <tr><td rowspan="2">Bio</td><td>Intelligent</td></tr>
          <tr><td>Strong</td></tr>
        </table>"""
    )
    res = extract_wiki(html)
    rows = res.tables[0]["rows"]
    assert rows[0]["cells"] == {"Group": "Bio", "Name": "Intelligent"}
    # The rowspan'd "Bio" must carry down — not leave the second row misaligned.
    assert rows[1]["cells"] == {"Group": "Bio", "Name": "Strong"}


def test_colspan_value_is_replicated() -> None:
    html = _wrap(
        """<table class="wikitable">
          <tr><th>A</th><th>B</th><th>C</th></tr>
          <tr><td colspan="2">wide</td><td>z</td></tr>
        </table>"""
    )
    res = extract_wiki(html)
    assert res.tables[0]["rows"][0]["cells"] == {"A": "wide", "B": "wide", "C": "z"}


def test_hierarchical_header_folds_duplicate_rowspan() -> None:
    # "Origin" spans both header rows via rowspan; must stay "Origin", not "Origin / Origin".
    html = _wrap(
        """<table class="wikitable">
          <tr><th rowspan="2">Origin</th><th colspan="2">Effects</th></tr>
          <tr><th>Bonus</th><th>Penalty</th></tr>
          <tr><td>X</td><td>+1</td><td>-1</td></tr>
        </table>"""
    )
    res = extract_wiki(html)
    assert res.tables[0]["columns"] == ["Origin", "Effects / Bonus", "Effects / Penalty"]


def test_duplicate_column_names_disambiguated() -> None:
    html = _wrap(
        """<table class="wikitable">
          <tr><th>Name</th><th>Name</th></tr>
          <tr><td>a</td><td>b</td></tr>
        </table>"""
    )
    res = extract_wiki(html)
    assert res.tables[0]["columns"] == ["Name", "Name_2"]


def test_cell_normalization_img_br_list_link_sortkey() -> None:
    html = _wrap(
        """<table class="wikitable">
          <tr><th>Col</th></tr>
          <tr><td>
            <span class="sortkey" style="display:none">9999</span>
            <img alt="Cosmic Storms" src="x.png"/> line1<br/>line2
            <a href="/Foo">FooLink</a>
            <ul><li>one</li><li>two</li></ul>
          </td></tr>
        </table>"""
    )
    res = extract_wiki(html)
    cell = res.tables[0]["rows"][0]["cells"]["Col"]
    assert "Cosmic Storms" in cell      # img alt
    assert "line1" in cell and "line2" in cell  # <br> separated, not glued
    assert "line1line2" not in cell
    assert "FooLink" in cell            # link text
    assert "one" in cell and "two" in cell  # list items
    assert "9999" not in cell           # hidden sortkey dropped


def test_nested_table_flattened_into_parent_cell() -> None:
    html = _wrap(
        """<table class="wikitable">
          <tr><th>Outer</th></tr>
          <tr><td>before
            <table class="wikitable"><tr><td>inner</td></tr></table>
          after</td></tr>
        </table>"""
    )
    res = extract_wiki(html)
    # Only the top-level table is emitted; nested content folds into the cell.
    assert len(res.tables) == 1
    cell = res.tables[0]["rows"][0]["cells"]["Outer"]
    assert "before" in cell and "inner" in cell and "after" in cell


def test_section_header_row_labels_following_rows() -> None:
    html = _wrap(
        """<table class="wikitable">
          <tr><th>Name</th><th>Val</th></tr>
          <tr><th colspan="2">Group A</th></tr>
          <tr><td>x</td><td>1</td></tr>
        </table>"""
    )
    res = extract_wiki(html)
    row = res.tables[0]["rows"][0]
    assert row["section"] == "Group A"
    assert row["cells"] == {"Name": "x", "Val": "1"}


def test_prose_extracted_without_navboxes() -> None:
    html = """<html><body><div id="mw-content-text"><div class="mw-parser-output">
      <p>The origin represents the background of a species.</p>
      <div class="navbox">NAVNOISE</div>
      <div class="toc">TOC</div>
    </div></div></body></html>"""
    res = extract_wiki(html)
    assert "origin represents the background" in res.content
    assert "NAVNOISE" not in res.content
    assert "TOC" not in res.content


def test_golden_origin_storm_chasers_row() -> None:
    """Real Origin page: the Storm Chasers row (previously lost) is recovered with
    correctly-aligned columns. Version-pinned values live only in this offline test."""
    res = extract_wiki(_load_fixture("origin.html.gz"))
    assert "Storm Chasers" in res.content

    main = next(
        (t for t in res.tables
         if {"Origin", "Effects", "Requirements", "Spawn weight", "DLC"}.issubset(t["columns"])),
        None,
    )
    assert main is not None, "Origin page must expose the selectable-origins table"

    storm = next((r for r in main["rows"] if "Storm Chasers" in r["cells"]["Origin"]), None)
    assert storm is not None, "Storm Chasers row must be present"
    assert "1 (once)" in storm["cells"]["Spawn weight"]
    assert "Cosmic Storms" in storm["cells"]["DLC"]
    # Effects / Requirements columns must carry data (the original failure mode).
    assert storm["cells"]["Effects"].strip()
    assert storm["cells"]["Requirements"].strip()


def test_golden_origin_no_empty_data_rows() -> None:
    """No data row should be entirely empty — the symptom of stripped cells."""
    res = extract_wiki(_load_fixture("origin.html.gz"))
    main = next(
        t for t in res.tables
        if {"Origin", "Effects", "Spawn weight"}.issubset(t["columns"])
    )
    for r in main["rows"]:
        assert any(v.strip() for v in r["cells"].values())


def test_content_includes_table_values() -> None:
    html = _wrap(
        """<table class="wikitable">
          <tr><th>Origin</th><th>DLC</th></tr>
          <tr><td>Storm Chasers</td><td>Cosmic Storms</td></tr>
        </table>""",
        prose="Intro text.",
    )
    res = extract_wiki(html)
    # FTS content must contain the flattened table values, so search can hit them.
    assert "Storm Chasers" in res.content
    assert "Cosmic Storms" in res.content
    assert "Intro text" in res.content
