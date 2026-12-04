"""Finding accounts by email, and the alias Supabase Auth knows them by (design 6.4)."""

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
