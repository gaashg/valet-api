# valet — Copyright (C) 2026 Gaash
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU Affero General Public License as published
# by the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version. See <https://www.gnu.org/licenses/>.
#
# Additional terms under Section 7(b): see the NOTICE file.
"""Every error code the API answers with, its HTTP statuses and what it means.

Design 9.2 points here instead of listing the codes (open issue 28, row 6). The Hebrew
message of each code is in `app.strings.ERRORS`, and `ApiError` refuses a code that
isn't in both. tests/test_error_codes.py checks that every `ApiError(status, "CODE")`
in app/ uses a status listed here.
"""

from typing import NamedTuple


class Code(NamedTuple):
    statuses: tuple[int, ...]
    meaning: str


CODES: dict[str, Code] = {
    # Signing in and the account (design 6.2, 6.4)
    "UNAUTHENTICATED": Code((401,), "No token, or an expired or revoked one."),
    "SESSION_EXPIRED": Code((401,), "30 days since the session's login (open issue 21)."),
    "INVALID_CREDENTIALS": Code((401,), "Login with a wrong email or password."),
    "EMAIL_NOT_CONFIRMED": Code((403,), "Login before the email's confirmation link."),
    "INVALID_LINK": Code((400,), "An email link or one-time code that is wrong or expired."),
    "WEAK_PASSWORD": Code((422,), "A password shorter than 10 characters."),
    "SAME_PASSWORD": Code((422,), "A new password equal to the current one."),
    "COMMON_PASSWORD": Code((422,), "A password on the common-password list (open issue 11a)."),
    "RESET_LINK_REQUIRED": Code((403,), "Setting a password without a fresh reset session."),
    "INVALID_EMAIL": Code((422,), "An email address that can't be valid."),
    "SAME_EMAIL": Code((422,), "Changing the email address to the one the account has."),
    "EMAIL_TAKEN": Code((409,), "Changing the email address to one another account has."),
    "EMAIL_CHANGE_LOCKED": Code((409,), "Changing the email address within 7 days of a change."),
    "ACCOUNT_BLOCKED": Code(
        (403,), 'Login to an account its old address blocked with "not me" (decision 31).'
    ),
    "EMAIL_LINK_NOT_ALLOWED": Code(
        (403,), "A building admin's email link for an admin: only the system admin makes it."
    ),
    "MFA_REQUIRED": Code((403,), "An admin's request without two-factor (aal2), or MFA not set."),
    "MFA_INVALID_CODE": Code((400,), "A wrong two-factor code."),
    "MFA_STALE": Code((403,), "An admin route, over 2 hours after the last two-factor code."),
    "MFA_FRESH_REQUIRED": Code(
        (403,), "An action that needs a two-factor code from the last 5 minutes (open issue 21)."
    ),
    "ADULT_REQUIRED": Code((422,), "Signing up or agreeing without confirming age 18+ (DR-16)."),
    "CONSENT_REQUIRED": Code((403,), "The caller hasn't agreed to the current privacy policy."),
    "PRIVACY_CHANGED": Code((409,), "Agreeing to a policy version that is no longer current."),
    "ACCOUNT_NOT_FOUND": Code((404,), "The system admin named an email with no account."),
    "SYSTEM_ADMIN_ACCOUNT": Code(
        (409,), "Deleting the system admin's account before handing over."
    ),
    # Membership and permissions
    "NOT_ACTIVE_MEMBER": Code((403,), "The caller isn't an active member of the building."),
    "NO_BUILDING": Code((403,), "The caller belongs to no building."),
    "BUILDING_REQUIRED": Code((400,), "A member of several buildings didn't say which one."),
    "FORBIDDEN": Code((403,), "The caller's role doesn't allow this action."),
    "INVALID_JOIN_CODE": Code((400,), "A wrong building code."),
    "ALREADY_MEMBER": Code((409,), "Joining or inviting someone already in the building."),
    "ACCOUNT_EXISTS": Code((409,), "A join request without an account, for an email that has one."),
    "INVITE_INVALID": Code((400,), "An invite that is used, cancelled or expired."),
    "MEMBER_NOT_FOUND": Code((404,), "No such member, or join request, in the admin's building."),
    "CANNOT_CHANGE_SELF": Code((400,), "An admin changing their own status."),
    "INVALID_STATUS_CHANGE": Code(
        (409,), "A status change the member's current status doesn't allow."
    ),
    "REPLACE_NEEDS_SPOT": Code((400,), "Inviting a replacing resident without a spot."),
    "INVITE_TOO_MANY_SPOTS": Code(
        (400,), "An invite with more spots than the building's max_spots_per_invite."
    ),
    "SPOT_HELD_BY_ADMIN": Code((409,), "A building admin replacing another admin's spot (CR-2)."),
    "LAST_ADMIN": Code((409,), "Replacing or removing the building's last admin."),
    "BUILDING_NOT_FOUND": Code((404,), "No such building (system admin)."),
    # Spots, plans and settings
    "SPOT_NOT_FOUND": Code((400, 404), "No such spot in the building (400 when named in a body)."),
    "SPOT_NUMBER_TAKEN": Code((409,), "A spot number already used in the building."),
    "NOT_YOUR_SPOT": Code((403,), "Publishing or reporting for a spot the caller isn't assigned."),
    "SPOT_INACTIVE": Code((409,), "An action on a spot that is turned off."),
    "SPOT_HAS_BOOKINGS": Code(
        (409,), "Turning off a spot with future bookings, unconfirmed (CR-17)."
    ),
    "SETTING_LOCKED": Code((409,), "A building setting fixed for every building (DR-4)."),
    "IMAGE_INVALID": Code((422,), "A plan image that isn't PNG, JPEG or WebP."),
    "IMAGE_TOO_LARGE": Code((413,), "A plan image over 4MB."),
    "MAP_NOT_FOUND": Code((404,), "No such floor plan."),
    # Free time and bookings (design 7, 9.2)
    "INVALID_RANGE": Code((422,), "An end that isn't after the start."),
    "IN_THE_PAST": Code((422,), "A time that has already passed."),
    "WINDOW_TOO_SHORT": Code((422,), "Free time shorter than 30 minutes."),
    "TOO_FAR_AHEAD": Code((422,), "A time beyond the building's booking horizon."),
    "BOOKING_TOO_LONG": Code((422,), "A booking longer than the building allows."),
    "HAS_BOOKINGS": Code((409,), "Withdrawing booked free time without a cancel reason."),
    "RULE_NOT_FOUND": Code((404,), "No such weekly free-time rule."),
    "SPOT_TAKEN": Code((409,), "The spot was booked by someone else at that time."),
    "OUTSIDE_AVAILABILITY": Code((422,), "Booking a time the spot wasn't published for."),
    "BOOKING_NOT_FOUND": Code((404,), "No such booking that the caller may see."),
    "NOT_YOUR_BOOKING": Code((403,), "The spot's owner doing what only the booker may."),
    "BOOKING_CLOSED": Code((409,), "Changing a booking that ended or was cancelled."),
    "BOOKING_STARTED": Code((409,), "Cancelling a booking that already started."),
    "NOT_STARTED": Code((409,), "Ending now a booking that hasn't started."),
    "CANT_THANK": Code((409,), "Thanking for a booking that hasn't started or was cancelled."),
    "REASON_REQUIRED": Code((422,), "An owner cancelling a booking without a reason."),
    "LIMIT_REACHED": Code(
        (429,), "A cap: future bookings per person (CR-16), or weekly rules per spot."
    ),
    # Reports, requests, guests and messages
    "TOO_MANY_REPORTS": Code((429,), "More than 5 'my spot is taken' reports in an hour."),
    "REPORT_NOT_FOUND": Code((404,), "No such report that the caller may see."),
    "REPORT_CLOSED": Code((409,), "Acting on a closed report."),
    "TOO_MANY_REQUESTS": Code((429,), "More than 5 open parking requests at once."),
    "REQUEST_NOT_FOUND": Code((404,), "No such parking request."),
    "REQUEST_CLOSED": Code((409,), "Answering a request that was filled, cancelled or started."),
    "REQUEST_STARTED": Code((422,), "A parking request that doesn't start in the future."),
    "SPOTS_AVAILABLE": Code((409,), "A request when free spots already cover the time."),
    "SPOT_REQUIRED": Code((422,), "Offering for a request without choosing a spot."),
    "TOO_MANY_MESSAGES": Code((429,), "Over the admin's daily building or member messages."),
    "PASS_INVALID": Code((404,), "A guest link that is revoked, expired or unknown."),
    "PASS_NOT_FOUND": Code((404,), "No such guest link for the caller's booking."),
    "ALREADY_CLAIMED": Code((409,), "'חניתי כאן' on a spot another guest browser claimed."),
    "NOT_YOUR_CLAIM": Code((403,), "'פיניתי' from a browser that didn't claim the spot."),
    "GUEST_NOT_STARTED": Code((409,), "A guest's 'פיניתי' before the booking starts."),
    # Load, channels and the service
    "RATE_LIMITED": Code(
        (429,), "Too many attempts: per address, per email, or a test notification a minute."
    ),
    "CHANNEL_UNAVAILABLE": Code((503,), "A notification channel with no settings on this server."),
    "SERVICE_UNAVAILABLE": Code((503,), "Supabase Auth or Storage failed or is holding requests."),
    "MAINTENANCE": Code((503,), "The database is behind the code's migrations (DR-9)."),
    "TRY_AGAIN": Code((409,), "A deadlock or serialization failure; a retry should work."),
    # The framework's own answers, and a failure nothing else caught (CR-14)
    "NOT_FOUND": Code((404,), "An unknown path."),
    "METHOD_NOT_ALLOWED": Code((405,), "A method the path doesn't have."),
    "BAD_REQUEST": Code((400,), "Another 4xx from the framework, such as a body it can't read."),
    "INTERNAL_ERROR": Code((500,), "An unhandled exception, or a 5xx from the framework."),
    "VALIDATION_ERROR": Code((422,), "A body or query that fails its schema; `fields` names them."),
}
