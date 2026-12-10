# valet — Copyright (C) 2026 Gaash
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU Affero General Public License as published
# by the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version. See <https://www.gnu.org/licenses/>.
#
# Additional terms under Section 7(b): see the NOTICE file.
"""The list of error codes (app/error_codes.py) matches the messages and the code."""

import ast
from pathlib import Path

import pytest

from app.error_codes import CODES
from app.errors import ApiError
from app.strings import ERRORS

APP = Path(__file__).resolve().parent.parent / "app"


def _raised() -> list[tuple[str, int, int | None, str]]:
    """Every ApiError(status, "CODE") in app/: (file, line, status, code)."""
    found = []
    for path in sorted(APP.rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if not (isinstance(node, ast.Call) and getattr(node.func, "id", None) == "ApiError"):
                continue
            status, code = node.args[:2]
            if isinstance(code, ast.Constant):
                number = status.value if isinstance(status, ast.Constant) else None
                found.append((path.relative_to(APP).as_posix(), node.lineno, number, code.value))
    return found


def test_every_code_has_a_meaning_and_a_message() -> None:
    assert set(CODES) == set(ERRORS)
    for name, code in CODES.items():
        assert code.statuses and code.meaning.strip(), name
        assert all(400 <= status < 600 for status in code.statuses), name


def test_every_raised_code_is_listed_with_its_status() -> None:
    raised = _raised()
    assert len(raised) > 100  # the scan finds the calls
    wrong = [
        f"{file}:{line} {status} {code}"
        for file, line, status, code in raised
        if code not in CODES or status not in CODES[code].statuses
    ]
    assert wrong == []


def test_every_listed_code_is_used() -> None:
    used = {code for _, _, _, code in _raised()}
    # The framework's handlers in app/errors.py pick these from the status.
    by_status = {"METHOD_NOT_ALLOWED", "BAD_REQUEST"}
    assert set(CODES) - used == by_status


def test_api_error_refuses_an_unlisted_code() -> None:
    with pytest.raises(ValueError):
        ApiError(400, "NOT_A_CODE")
