# valet — Copyright (C) 2026 Gaash
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU Affero General Public License as published
# by the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version. See <https://www.gnu.org/licenses/>.
#
# Additional terms under Section 7(b): see the NOTICE file.

"""Keep the license header at the top of every source file, in each language's own
comment syntax (see NOTICE).

    uv run python -m devtools.license_headers          # add it where it is missing
    uv run python -m devtools.license_headers --check  # only list the files without it

tests/test_license_headers.py fails when a source file has no header. Empty files
(such as an empty ``__init__.py``) don't need one.
"""

import argparse
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
FOLDERS = ("app", "tests", "migrations", "devtools", "ops")

LINES = (
    "valet — Copyright (C) 2026 Gaash",
    "",
    "This program is free software: you can redistribute it and/or modify",
    "it under the terms of the GNU Affero General Public License as published",
    "by the Free Software Foundation, either version 3 of the License, or",
    "(at your option) any later version. See <https://www.gnu.org/licenses/>.",
    "",
    "Additional terms under Section 7(b): see the NOTICE file.",
)

# The line comment of each language. Mako is the template of new migrations, so every
# migration gets the header too.
COMMENT = {".py": "#", ".mako": "#", ".sql": "--"}

# Lines that must stay first: a shebang, then a Python encoding declaration.
FIRST_LINES = re.compile(r"#!|#.*coding[:=]")


def header(suffix: str) -> str:
    mark = COMMENT[suffix]
    return "".join(f"{mark} {line}\n" if line else f"{mark}\n" for line in LINES)


def source_files() -> list[Path]:
    files: list[Path] = []
    for folder in FOLDERS:
        files += (
            path
            for path in (ROOT / folder).rglob("*")
            if path.suffix in COMMENT and path.is_file() and "__pycache__" not in path.parts
        )
    return sorted(files)


def _split(text: str) -> tuple[str, str]:
    """The lines that must stay first, and the rest."""
    lines = text.splitlines(keepends=True)
    count = 0
    while count < min(2, len(lines)) and FIRST_LINES.match(lines[count]):
        count += 1
    return "".join(lines[:count]), "".join(lines[count:])


def with_header(path: Path, text: str) -> str:
    """The file's text with the header in place: after a shebang or an encoding line,
    and before everything else, the module docstring included."""
    first, rest = _split(text)
    separator = f"{COMMENT[path.suffix]}\n" if first else ""
    if rest.startswith(separator + header(path.suffix)):
        return text
    return first + separator + header(path.suffix) + "\n" + rest


def missing() -> list[str]:
    """The source files without the header, relative to the repo root."""
    out = []
    for path in source_files():
        text = path.read_text(encoding="utf-8")
        if text and with_header(path, text) != text:
            out.append(path.relative_to(ROOT).as_posix())
    return out


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--check", action="store_true", help="only list files without it")
    args = parser.parse_args()
    files = missing()
    for name in files:
        print(name)
        if not args.check:
            path = ROOT / name
            text = path.read_text(encoding="utf-8")
            path.write_text(with_header(path, text), encoding="utf-8", newline="\n")
    return 1 if args.check and files else 0


if __name__ == "__main__":
    sys.exit(main())
