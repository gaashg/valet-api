# valet — Copyright (C) 2026 Gaash
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU Affero General Public License as published
# by the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version. See <https://www.gnu.org/licenses/>.
#
# Additional terms under Section 7(b): see the NOTICE file.

"""Building admin: members and invites (design 7.2, 7.3, 9.1)."""

import logging
import uuid
from collections.abc import Callable
from datetime import datetime
from enum import StrEnum
from typing import Annotated

import sqlalchemy as sa
from fastapi import APIRouter, Depends, Response
from pydantic import BaseModel, Field

from app.auth.access import BuildingAdmin, DbSession, require_fresh_mfa
from app.auth.gotrue import GoTrueClient, get_gotrue_factory
from app.errors import ApiError, error_responses
from app.mail.sender import Mailer, failure, get_mailer
from app.mail.templates import render
from app.models import Invite, Profile, Role
from app.models.enums import InviteKind, MemberRole, MemberStatus
from app.services import join_requests, mail_budget, members, notifications
from app.services.accounts import MAX_EMAIL_LENGTH, clean_email
from app.services.members import MAX_SPOTS_PER_REQUEST, MemberAction, member_spots
from app.services.spots import building_spots, natural_key, spot_numbers
from app.timeslots import Now

log = logging.getLogger(__name__)

router = APIRouter(prefix="/admin", tags=["admin"])

ADMIN_ERRORS = error_responses(401, 403)


class MemberOut(BaseModel):
    """What the admin sees about a resident: name and phone, never the email (design 6.1)."""

    # A join request from someone with no account yet (open issue 13) has its own id
    # here, and is pending. Approve and reject take it like any member's id.
    user_id: uuid.UUID
    full_name: str | None
    phone: str | None
    role: MemberRole
    status: MemberStatus
    spots: list[str]
    status_changed_at: datetime
    blocked: bool = Field(
        default=False,
        description='The old address blocked the account with "not me" after an email '
        "change; a one-time email link opens it (decision 31).",
    )


@router.get("/members", response_model=list[MemberOut], responses=ADMIN_ERRORS)
def list_members(admin: BuildingAdmin, db: DbSession) -> list[MemberOut]:
    """Everyone in the building except those who left. Pending requests first."""
    roles = db.scalars(
        sa.select(Role).where(
            Role.building_id == admin.building.id, Role.status != MemberStatus.LEFT
        )
    ).all()
    ids = [role.user_id for role in roles]
    profiles = {
        p.user_id: p for p in db.scalars(sa.select(Profile).where(Profile.user_id.in_(ids)))
    }
    spots = building_spots(db, admin.building.id)
    out = [
        MemberOut(
            user_id=role.user_id,
            full_name=profiles[role.user_id].full_name,
            phone=profiles[role.user_id].phone,
            role=role.role,
            status=role.status,
            spots=spot_numbers(member_spots(spots, role)),
            status_changed_at=role.status_changed_at,
            blocked=profiles[role.user_id].blocked_at is not None,
        )
        for role in roles
    ]
    out += [
        MemberOut(
            user_id=request.id,
            full_name=request.full_name,
            phone=request.phone,
            role=MemberRole.RESIDENT,
            status=MemberStatus.PENDING,
            spots=spot_numbers(join_requests.asked_for(spots, request)),
            status_changed_at=request.created_at,
        )
        for request in join_requests.of_building(db, admin.building.id)
    ]
    out.sort(key=lambda m: (m.status != MemberStatus.PENDING, m.full_name or ""))
    return out


# Removing a resident and appointing an admin (design review DR-15).
FRESH_MFA_ACTIONS = frozenset({MemberAction.LEFT, MemberAction.MAKE_ADMIN})


@router.post(
    "/members/{user_id}/{action}",
    status_code=204,
    response_class=Response,
    responses=error_responses(400, 401, 403, 404, 409),
)
def change_member(
    user_id: uuid.UUID,
    action: MemberAction,
    admin: BuildingAdmin,
    db: DbSession,
    gotrue: Annotated[Callable[[], GoTrueClient], Depends(get_gotrue_factory)],
    mailer: Annotated[Mailer, Depends(get_mailer)],
    now: Now,
) -> None:
    """Approve, suspend, mark as left, or reject a pending request.

    Marking a resident as left, or making them an admin, needs a two-factor code from the
    last 5 minutes (open issue 21): 403 MFA_FRESH_REQUIRED.
    """
    if join_requests.find(db, admin.building.id, user_id) is not None:
        _answer_request(db, gotrue, mailer, admin, user_id, action, now)
        return
    if action in FRESH_MFA_ACTIONS:
        require_fresh_mfa(admin.caller.principal)
    members.change_status(db, admin.building.id, admin.user_id, user_id, action, now)
    db.commit()
    notifications.send_pending(db, now)


def _answer_request(
    db: DbSession,
    gotrue_factory: Callable[[], GoTrueClient],
    mailer: Mailer,
    admin: BuildingAdmin,
    request_id: uuid.UUID,
    action: MemberAction,
    now: datetime,
) -> None:
    """A join request from someone with no account: approve makes the account."""
    building = admin.building
    gotrue = None
    if action == MemberAction.APPROVE:
        gotrue = gotrue_factory()
        answered = join_requests.approve(db, gotrue, building, admin.user_id, request_id, now)
    elif action in (MemberAction.REJECT, MemberAction.LEFT):
        answered = join_requests.reject(db, building, admin.user_id, request_id)
    else:
        raise ApiError(409, "INVALID_STATUS_CHANGE")
    try:
        db.commit()
    except Exception:
        db.rollback()
        if gotrue is not None and answered is not None and answered.alias is not None:
            _forget_auth_user(gotrue, request_id)
        raise
    notifications.send_pending(db, now)
    if answered is not None:
        join_requests.send_answer(db, gotrue, mailer, answered, now)


def _forget_auth_user(gotrue: GoTrueClient, user_id: uuid.UUID) -> None:
    """The account was made in Supabase, but not here: take it back."""
    try:
        gotrue.admin_delete_user(user_id)
    except Exception as error:
        log.error("join approve: auth user left behind (%s)", type(error).__name__)


class InviteIn(BaseModel):
    kind: InviteKind
    spots: list[str] = Field(default_factory=list, max_length=MAX_SPOTS_PER_REQUEST)
    # Optional: the link is emailed once, and the address is not stored. Without it, the
    # admin shares the link from the phone's share menu.
    email: str | None = Field(default=None, max_length=MAX_EMAIL_LENGTH)


class InviteCreatedOut(BaseModel):
    id: uuid.UUID
    link: str  # shown once: only the token's hash is stored
    expires_at: datetime
    emailed: bool


@router.post(
    "/invites",
    status_code=201,
    response_model=InviteCreatedOut,
    responses=error_responses(400, 401, 403, 409, 422),
)
def create_invite(
    body: InviteIn,
    admin: BuildingAdmin,
    db: DbSession,
    mailer: Annotated[Mailer, Depends(get_mailer)],
    now: Now,
) -> InviteCreatedOut:
    email = None
    if body.email:
        email = clean_email(body.email)
        if email is None:
            raise ApiError(422, "INVALID_EMAIL")
    invite, token = members.create_invite(
        db, admin.building, admin.user_id, body.kind, body.spots, now
    )
    db.commit()
    link = members.invite_link(token)
    emailed = False
    if email is not None and not mail_budget.spend_invite(db, admin.building.id, now):
        log.warning("invite email skipped: the email budget is used up")
    elif email is not None:
        try:
            mailer.send(email, render("building_invite", building=admin.building.name, link=link))
            emailed = True
        except Exception as error:  # the admin can still share the link
            log.warning("invite email failed (%s)", failure(error))
    return InviteCreatedOut(id=invite.id, link=link, expires_at=invite.expires_at, emailed=emailed)


class InviteState(StrEnum):
    OPEN = "open"
    USED = "used"
    EXPIRED = "expired"


class InviteOut(BaseModel):
    id: uuid.UUID
    kind: InviteKind
    spots: list[str]
    state: InviteState
    created_at: datetime
    expires_at: datetime
    used_at: datetime | None
    used_by_name: str | None  # "used by" (design 7.3)


@router.get("/invites", response_model=list[InviteOut], responses=ADMIN_ERRORS)
def list_invites(admin: BuildingAdmin, db: DbSession, now: Now) -> list[InviteOut]:
    invites = db.scalars(
        sa.select(Invite)
        .where(Invite.building_id == admin.building.id)
        .order_by(Invite.created_at.desc())
        .limit(100)
    ).all()
    user_ids = {invite.used_by for invite in invites if invite.used_by is not None}
    names = {
        p.user_id: p.full_name
        for p in db.scalars(sa.select(Profile).where(Profile.user_id.in_(user_ids)))
    }
    spots = building_spots(db, admin.building.id)
    given = members.used_invite_spots(db, invites)

    def state(invite: Invite) -> InviteState:
        if invite.used_at is not None:
            return InviteState.USED
        return InviteState.OPEN if invite.expires_at > now else InviteState.EXPIRED

    return [
        InviteOut(
            id=invite.id,
            kind=invite.kind,
            # A used invite's ids are cleared (open issue 2); one used before that
            # still has them.
            spots=sorted(given[invite.id], key=natural_key)
            if invite.id in given
            else spot_numbers(members.invite_spots(spots, invite)),
            state=state(invite),
            created_at=invite.created_at,
            expires_at=invite.expires_at,
            used_at=invite.used_at,
            used_by_name=names.get(invite.used_by) if invite.used_by else None,
        )
        for invite in invites
    ]
