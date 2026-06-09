from __future__ import annotations

import pytest

from stellaris_mcp.importer import is_qualifying, page_namespace


@pytest.mark.parametrize(
    "url,expected",
    [
        ("https://stellaris.paradoxwikis.com/Megastructures", None),
        ("https://stellaris.paradoxwikis.com/Special:RecentChanges", "special"),
        ("https://stellaris.paradoxwikis.com/Talk:Main", "talk"),
        ("https://stellaris.paradoxwikis.com/Stellaris_Wiki:Style", "stellaris_wiki"),
        ("https://stellaris.paradoxwikis.com/index.php?title=Special:Log", "special"),
        ("https://stellaris.paradoxwikis.com/Special%3ARecentChanges", "special"),
        ("https://stellaris.paradoxwikis.com/special:lowercase", "special"),
    ],
)
def test_page_namespace(url: str, expected) -> None:
    assert page_namespace(url) == expected


@pytest.mark.parametrize(
    "url",
    [
        "https://stellaris.paradoxwikis.com/Special:RecentChanges",
        "https://stellaris.paradoxwikis.com/Talk:Main",
        "https://stellaris.paradoxwikis.com/Stellaris_Wiki:Style",
        "https://stellaris.paradoxwikis.com/index.php?title=Special:Log",
        "https://stellaris.paradoxwikis.com/Special%3ARecentChanges",
        "https://stellaris.paradoxwikis.com/Empire?action=edit",
        "https://stellaris.paradoxwikis.com/Empire?oldid=123",
        "https://stellaris.paradoxwikis.com/Empire?diff=1&oldid=2",
    ],
)
def test_excluded_urls_not_qualifying(url: str) -> None:
    assert is_qualifying(url, "some content", 200) is False


def test_empty_and_non200_not_qualifying() -> None:
    good = "https://stellaris.paradoxwikis.com/Empire"
    assert is_qualifying(good, "", 200) is False
    assert is_qualifying(good, "   ", 200) is False
    assert is_qualifying(good, None, 200) is False
    assert is_qualifying(good, "content", 404) is False


def test_good_page_qualifies() -> None:
    assert is_qualifying(
        "https://stellaris.paradoxwikis.com/Empire", "real content", 200
    ) is True
