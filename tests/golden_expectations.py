"""Version-pinned canary rows for offline golden-fixture regression.

Captured once from the live wiki (``tests/fixtures/*.html.gz``) on 2026-06-15.
Asserting these *exact* game values offline locks in the rowspan/colspan
flattening fix: a regression that drops or misaligns a column would move these
values out of their named cell. These values are intentionally NOT checked at
publish time (a legitimate wiki edit must never block a publish — see
``stellaris_mcp.golden`` for the version-independent runtime gate).

Each canary asserts ``substring in cell[column]`` so icon-alt noise in a cell
does not cause spurious failure, while still catching column misalignment
(the original bug put values in the wrong column).
"""

from __future__ import annotations

# url -> {"first_column": str, "rows": [{"match": (col, substr),
#                                        "expect": {col: substr, ...}}]}
GOLDEN_CANARIES = {
    "origin": {
        "first_column": "Origin",
        "rows": [
            {
                "match": ("Origin", "Storm Chasers"),
                "expect": {
                    "Spawn weight": "1 (once)",
                    "DLC": "Cosmic Storms",
                    "Effects": "Cosmic Storm Devastation",
                },
            },
        ],
    },
    "biological_traits": {
        "first_column": "Trait",
        "rows": [
            {
                "match": ("Trait", "Intelligent"),
                "expect": {
                    "Trait points": "2",
                    "Effects": "+10%",
                    "Description": "highly intelligent",
                },
            },
        ],
    },
    "civics": {
        "first_column": "Civic",
        "rows": [
            {
                "match": ("Civic", "Agrarian Idyll"),
                "expect": {
                    "Effects": "+400 Housing from Agriculture",
                    "Galactic Paragons.png Council position": "Elder Farmer",
                },
            },
        ],
    },
}
