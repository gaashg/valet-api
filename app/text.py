# valet — Copyright (C) 2026 Gaash
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU Affero General Public License as published
# by the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version. See <https://www.gnu.org/licenses/>.
#
# Additional terms under Section 7(b): see the NOTICE file.

"""Cutting text for short channels without breaking a character apart."""

import unicodedata

ELLIPSIS = "…"
ZWJ = "‍"  # joins emoji into one: 👩‍👩‍👧


def _belongs_to_previous(char: str) -> bool:
    """Marks, joiners, variation selectors, skin tones and flag tags: never alone."""
    code = ord(char)
    return (
        unicodedata.category(char) in ("Mn", "Mc", "Me")  # Hebrew points, accents, U+FE0F
        or char == ZWJ
        or 0x1F3FB <= code <= 0x1F3FF  # skin tone modifiers
        or 0xE0020 <= code <= 0xE007F  # tags, in subdivision flags
    )


def _is_regional(char: str) -> bool:
    return 0x1F1E6 <= ord(char) <= 0x1F1FF  # two of these make one flag


def cut_text(text: str, limit: int) -> str:
    """At most ``limit`` characters, ending in an ellipsis when cut.

    The cut moves back so it never leaves a mark without its letter, half an emoji
    sequence or half a flag.
    """
    if len(text) <= limit:
        return text
    end = limit - len(ELLIPSIS)
    while end > 0 and (_belongs_to_previous(text[end]) or text[end - 1] == ZWJ):
        end -= 1
    if end > 0 and _is_regional(text[end]):
        run = 0
        while end - run > 0 and _is_regional(text[end - run - 1]):
            run += 1
        end -= run % 2  # an odd run before the cut ends in half a flag
    return text[:end].rstrip() + ELLIPSIS
