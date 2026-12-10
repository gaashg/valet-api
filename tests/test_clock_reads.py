# valet — Copyright (C) 2026 Gaash
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU Affero General Public License as published
# by the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version. See <https://www.gnu.org/licenses/>.
#
# Additional terms under Section 7(b): see the NOTICE file.

"""The app reads "now" through `app.timeslots`, so tests can move the clock."""

import re
from pathlib import Path

APP = Path(__file__).resolve().parents[1] / "app"
ALLOWED = {
    APP / "timeslots.py",
    # Expiry times checked by outside services (Supabase tokens, the VAPID JWT): these
    # must follow the real clock, not the app's.
    APP / "auth" / "gotrue.py",
    APP / "auth" / "tokens.py",  # session and two-factor ages (open issue 21)
    APP / "notify" / "webpush.py",
}
REAL_CLOCK = re.compile(r"\b(?:datetime\.now|datetime\.utcnow|date\.today|time\.time)\(")


def test_only_timeslots_reads_the_real_clock() -> None:
    offenders = [
        f"{path.relative_to(APP.parent)}:{number}"
        for path in sorted(APP.rglob("*.py"))
        if path not in ALLOWED
        for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1)
        if REAL_CLOCK.search(line)
    ]
    assert offenders == [], "use the Now dependency or app.timeslots.utc_now()"
