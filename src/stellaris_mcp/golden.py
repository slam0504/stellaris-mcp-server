"""Version-independent golden-page config for the publish-time runtime gate.

These describe the *structure* expected of three high-value aggregate pages
(Origin / Civics / Biological traits) so a re-crawl that silently drops table
columns is rejected before it can replace the live DB. Deliberately free of
version-pinned game values — those live in ``tests/golden_expectations.py`` and
are only asserted offline, so a legitimate wiki update never blocks a publish.
"""

from __future__ import annotations

from dataclasses import dataclass, field


@dataclass(frozen=True)
class GoldenPage:
    url: str
    # Canonical column names the main table must expose (after alias mapping).
    required_columns: frozenset[str]
    # Columns whose non-empty rate must clear ``min_column_nonempty_ratio``.
    key_columns: tuple[str, ...]
    # Observed-name -> canonical-name, applied before the subset/key checks so
    # minor header noise (icon alt text, capitalisation) does not fail the gate.
    column_aliases: dict[str, str] = field(default_factory=dict)


GOLDEN_PAGES: tuple[GoldenPage, ...] = (
    GoldenPage(
        url="https://stellaris.paradoxwikis.com/Origin",
        required_columns=frozenset({"Origin", "Effects", "Spawn weight"}),
        key_columns=("Origin", "Effects", "Spawn weight"),
        column_aliases={"Spawn Weight": "Spawn weight", "Weight": "Spawn weight"},
    ),
    GoldenPage(
        url="https://stellaris.paradoxwikis.com/Civics",
        required_columns=frozenset({"Civic", "Effects"}),
        key_columns=("Civic", "Effects"),
    ),
    GoldenPage(
        url="https://stellaris.paradoxwikis.com/Biological_traits",
        required_columns=frozenset({"Trait", "Effects", "Trait points"}),
        key_columns=("Trait", "Effects", "Trait points"),
        column_aliases={"Trait Points": "Trait points"},
    ),
)
