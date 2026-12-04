# valet — Copyright (C) 2026 Gaash
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU Affero General Public License as published
# by the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version. See <https://www.gnu.org/licenses/>.
#
# Additional terms under Section 7(b): see the NOTICE file.

"""Cutting text without breaking a character apart (app/text.py, CR-15)."""

import pytest

from app.text import cut_text


def test_short_text_is_kept() -> None:
    assert cut_text("חנייה 12 פנויה", 20) == "חנייה 12 פנויה"


def test_long_text_ends_in_an_ellipsis_within_the_limit() -> None:
    cut = cut_text("א" * 300, 200)
    assert len(cut) == 200 and cut.endswith("…")


@pytest.mark.parametrize(
    ("text", "kept"),
    [
        ("abc" + "ָ" + "d", "ab"),  # a Hebrew point stays with its letter
        ("ab" + "👍🏽" + "d", "ab"),  # a skin tone stays with its emoji
        ("ab" + "❤️" + "d", "ab"),  # the emoji variation selector
        ("ab" + "👩‍👧" + "d", "ab"),  # a ZWJ family is one picture
        ("a" + "🇮🇱🇺🇸" + "d", "a🇮🇱"),  # flags are pairs
    ],
)
def test_a_cut_never_splits_a_character(text: str, kept: str) -> None:
    limit = len(kept) + 2  # the cut falls inside the sequence; one place for "…"
    assert cut_text(text, limit) == kept + "…"
