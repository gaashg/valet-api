# valet — Copyright (C) 2026 Gaash
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU Affero General Public License as published
# by the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version. See <https://www.gnu.org/licenses/>.
#
# Additional terms under Section 7(b): see the NOTICE file.

"""Every source file carries the license header, in its language's comment syntax."""

from devtools.license_headers import missing


def test_every_source_file_has_the_license_header() -> None:
    assert missing() == [], "run: uv run python -m devtools.license_headers"
