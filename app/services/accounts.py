# valet — Copyright (C) 2026 Gaash
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU Affero General Public License as published
# by the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version. See <https://www.gnu.org/licenses/>.
#
# Additional terms under Section 7(b): see the NOTICE file.

"""Finding accounts by email, and the alias Supabase Auth knows them by (design 6.4)."""

from urllib.parse import urlencode

import sqlalchemy as sa
from sqlalchemy.orm import Session

from app.config import get_settings
from app.models import Profile
from app.security.email_hash import auth_alias, normalize_email
from app.security.runtime import get_email_hasher

MAX_EMAIL_LENGTH = 254


def clean_email(raw: str) -> str | None:
    """The normalized email, or None if it can't be an address.

    A light check on purpose: the confirmation email is the real test.
    """
    email = normalize_email(raw)
    if len(email) > MAX_EMAIL_LENGTH or any(c.isspace() for c in email):
        return None
    local, at, domain = email.rpartition("@")
    if not at or not local or "@" in local or "." not in domain.strip("."):
        return None
    return email


def confirmation_link(link_type: str, token_hash: str) -> str:
    """Always the app's own address: redirect_to from Supabase is ignored (design 6.2)."""
    base = get_settings().app_base_url.rstrip("/")
    return f"{base}/auth/confirm?{urlencode({'token_hash': token_hash, 'type': link_type})}"


def find_profile(db: Session, email: str) -> Profile | None:
    """Look up by every configured hash key, so login works during a key rotation."""
    candidates = get_email_hasher().candidates(email)
    return db.scalars(sa.select(Profile).where(Profile.email_hash.in_(candidates))).first()


def alias_of(profile: Profile) -> str:
    """Always derived from the stored hash, which is what Supabase Auth was given.

    After a hash key rotation the stored hash may come from an older key; the alias must
    still match the one Supabase has.
    """
    domain = get_settings().auth_alias_domain
    if not domain:
        raise RuntimeError("AUTH_ALIAS_DOMAIN is not set")
    return auth_alias(profile.email_hash, domain=domain)
