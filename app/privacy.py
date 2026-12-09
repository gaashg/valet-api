# valet — Copyright (C) 2026 Gaash
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU Affero General Public License as published
# by the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version. See <https://www.gnu.org/licenses/>.
#
# Additional terms under Section 7(b): see the NOTICE file.

"""The privacy policy version every member must have agreed to (design review DR-16,
open issue 29).

The policy's text ships with the web app (generated from ``docs/privacy-policy.md``);
the number lives only here. ``GET /api/me`` gives it as ``privacy_current``, and the web
app asks again when a member's agreed version is older. Until they agree, every route
but reading the profile, agreeing, the data export, deleting the account, logout and the
auth routes answers ``403 CONSENT_REQUIRED`` (``app/auth/access.py``).

To raise it after a material change: deploy the web app with the new text first, then
raise this number and deploy the API.
"""

from app.errors import ApiError

PRIVACY_VERSION = 1


def agreed_version(shown: int | None) -> int:
    """The version a person agrees to now. ``shown`` is the version their screen showed,
    if the app sent one: an app older than this server showed an older text, so it's
    refused with ``409 PRIVACY_CHANGED`` and the person reloads and reads it again."""
    if shown is not None and shown != PRIVACY_VERSION:
        raise ApiError(409, "PRIVACY_CHANGED")
    return PRIVACY_VERSION
