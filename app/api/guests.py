# valet — Copyright (C) 2026 Gaash
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU Affero General Public License as published
# by the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version. See <https://www.gnu.org/licenses/>.
#
# Additional terms under Section 7(b): see the NOTICE file.

"""Guest links: the booker's side, and the public guest page (module 9, design 8.6).

The guest page has no login. Its token travels in the request body, never in a path,
so it stays out of access logs; the web page keeps it after "#", which browsers never
send (design 6.5).
"""

import logging
import uuid
from datetime import datetime
from typing import Annotated

from fastapi import APIRouter, Depends, Request, Response
from pydantic import BaseModel, Field

from app.auth.access import ActiveMember, BuildingAdmin, DbSession
from app.errors import ApiError, error_responses
from app.ratelimit import count_pass_failure, limit_pass_requests
from app.services import guests as service
from app.services import notifications
from app.services.plans import Plan
from app.storage import StorageClient, StorageUnavailable, get_storage
from app.timeslots import Now

log = logging.getLogger(__name__)

router = APIRouter(prefix="/guest-passes", tags=["guests"])
admin_router = APIRouter(prefix="/admin/bookings", tags=["admin"])
public_router = APIRouter(
    prefix="/pass", tags=["guest page"], dependencies=[Depends(limit_pass_requests)]
)

# The plan image link on the guest page lasts 10 minutes (design 7.10 item 4).

Token = Annotated[str, Field(min_length=1, max_length=64)]


# --- the booker's side ------------------------------------------------------------------


class PassIn(BaseModel):
    booking_ids: list[uuid.UUID] = Field(min_length=1, max_length=20)


class PassOut(BaseModel):
    id: uuid.UUID
    booking_ids: list[uuid.UUID]  # the bookings it shows, without cancelled ones
    claimed: int  # how many of them a guest marked "חניתי כאן"
    open_count: int
    first_opened_at: datetime | None
    expires_at: datetime
    created_at: datetime


class NewPassOut(PassOut):
    token: str  # shown once; only its hash is kept


class PassesOut(BaseModel):
    passes: list[PassOut]


def _pass_out(info: service.PassInfo) -> dict:
    guest_pass = info.guest_pass
    return {
        "id": guest_pass.id,
        "booking_ids": info.booking_ids,
        "claimed": info.claimed,
        "open_count": guest_pass.open_count,
        "first_opened_at": guest_pass.first_opened_at,
        "expires_at": guest_pass.expires_at,
        "created_at": guest_pass.created_at,
    }


@router.post("", response_model=NewPassOut, responses=error_responses(401, 403, 404, 409, 422))
def create_pass(
    body: PassIn, member: ActiveMember, db: DbSession, now: Now, response: Response
) -> NewPassOut:
    """A link for a guest to some of the caller's open bookings (design 8.6 item 2).

    The bookings leave any older link. The token is in this answer only: the server
    keeps its hash, so a lost link means a new one.
    """
    guest_pass, token = service.create(db, member.building, member.user_id, body.booking_ids, now)
    response.headers["Cache-Control"] = "no-store"
    info = service.PassInfo(guest_pass, list(dict.fromkeys(body.booking_ids)), 0)
    return NewPassOut(**_pass_out(info), token=token)


@router.get("", response_model=PassesOut, responses=error_responses(401, 403))
def my_passes(member: ActiveMember, db: DbSession, now: Now) -> PassesOut:
    """The caller's links that still work."""
    infos = service.my_passes(db, member.building, member.user_id, now)
    return PassesOut(passes=[PassOut(**_pass_out(info)) for info in infos])


@router.delete("/{pass_id}", status_code=204, responses=error_responses(401, 403, 404))
def revoke_pass(pass_id: uuid.UUID, member: ActiveMember, db: DbSession, now: Now) -> Response:
    """The link stops working at once (design 7.10 item 13)."""
    service.revoke(db, member.building, member.user_id, pass_id, now)
    return Response(status_code=204)


@admin_router.delete(
    "/{booking_id}/guest-pass", status_code=204, responses=error_responses(401, 403, 404)
)
def admin_revoke_pass(
    booking_id: uuid.UUID, admin: BuildingAdmin, db: DbSession, now: Now
) -> Response:
    """The building admin stops a booking's guest link (design 3.2)."""
    service.revoke_for_booking(db, admin.building, booking_id, now)
    return Response(status_code=204)


# --- the guest page ---------------------------------------------------------------------


def optional_storage() -> StorageClient | None:
    try:
        return get_storage()
    except RuntimeError:  # not configured: the page shows no plan image
        return None


Storage = Annotated[StorageClient | None, Depends(optional_storage)]


class ViewIn(BaseModel):
    token: Token
    device: str | None = Field(default=None, max_length=64)  # from an earlier "חניתי כאן"
    opened: bool = False  # true on the page's first load only: counts a visit
    plans: bool = False  # include the parking plans


class ClaimIn(BaseModel):
    token: Token
    booking_id: uuid.UUID
    device: str | None = Field(default=None, max_length=64)


class VacateIn(BaseModel):
    token: Token
    booking_id: uuid.UUID
    device: str = Field(max_length=64)


class GuestSpotOut(BaseModel):
    booking_id: uuid.UUID
    number: str
    floor: str | None
    entrance: str | None
    start: datetime
    end: datetime
    state: str = Field(description="free | taken | mine")
    claimed_at: datetime | None  # only when "mine"
    can_vacate: bool


class PlanSpotOut(BaseModel):
    polygon: list[tuple[float, float]]
    booking_id: uuid.UUID | None  # a spot of this link; other spots are outlines only
    number: str | None


class PlanOut(BaseModel):
    floor: str
    width: int
    height: int
    image_url: str | None  # expires after 10 minutes; null if storage didn't answer
    spots: list[PlanSpotOut]


class GuestViewOut(BaseModel):
    released: bool  # this browser's spot was released: show only the thank-you
    # Every spot is taken, none by this browser: show only the building's name and
    # "החנייה כבר בשימוש" (DR-17). A browser that hasn't parked sees only free spots.
    in_use: bool = False
    building: str | None
    booker: str | None  # first name only
    instructions: str
    address: str  # for Waze and Google Maps; empty: no buttons
    spots: list[GuestSpotOut]
    plans: list[PlanOut]


class ClaimOut(BaseModel):
    device: str  # keep it in this browser: "פיניתי" needs it
    view: GuestViewOut


def plans_out(plans: list[Plan], storage: StorageClient | None) -> list[PlanOut]:
    """The plans with a signed link to each image (10 minutes)."""
    links: dict[str, str] = {}
    if plans and storage is not None:
        try:
            links = storage.signed_urls([p.image_path for p in plans])
        except StorageUnavailable as error:
            log.warning("signing guest plan links failed (%s)", error.status_code)
    return [
        PlanOut(
            floor=plan.floor,
            width=plan.width,
            height=plan.height,
            image_url=links.get(plan.image_path),
            spots=[
                PlanSpotOut(polygon=s.polygon, booking_id=s.booking_id, number=s.number)
                for s in plan.spots
            ],
        )
        for plan in plans
    ]


def _view_out(view: service.GuestView, storage: StorageClient | None = None) -> GuestViewOut:
    return GuestViewOut(
        released=view.released,
        in_use=view.in_use,
        building=view.building,
        booker=view.booker,
        instructions=view.instructions,
        address=view.address,
        spots=[GuestSpotOut(**vars(spot)) for spot in view.spots],
        plans=plans_out(view.plans, storage),
    )


def _private(response: Response) -> None:
    response.headers["Cache-Control"] = "no-store"
    response.headers["X-Robots-Tag"] = "noindex"
    response.headers["Referrer-Policy"] = "no-referrer"


def _counting_failures(request: Request, error: ApiError) -> ApiError:
    if error.code == "PASS_INVALID":
        count_pass_failure(request)
    return error


@public_router.post("/view", response_model=GuestViewOut, responses=error_responses(404, 429))
def guest_view(
    body: ViewIn, request: Request, response: Response, db: DbSession, storage: Storage, now: Now
) -> GuestViewOut:
    """The guest page (screen 20). 404 PASS_INVALID for any link that doesn't work."""
    try:
        view = service.view(db, body.token, body.device, body.opened, body.plans, now)
    except ApiError as error:
        raise _counting_failures(request, error) from None
    _private(response)
    return _view_out(view, storage)


@public_router.post(
    "/claim", response_model=ClaimOut, responses=error_responses(404, 409, 422, 429)
)
def guest_claim(
    body: ClaimIn, request: Request, response: Response, db: DbSession, now: Now
) -> ClaimOut:
    """ "חניתי כאן". 409 ALREADY_CLAIMED if another browser marked the spot first."""
    try:
        device, view = service.claim(db, body.token, body.booking_id, body.device, now)
    except ApiError as error:
        raise _counting_failures(request, error) from None
    notifications.send_pending(db, now)
    _private(response)
    return ClaimOut(device=device, view=_view_out(view))


@public_router.post(
    "/vacate", response_model=GuestViewOut, responses=error_responses(403, 404, 409, 422, 429)
)
def guest_vacate(
    body: VacateIn, request: Request, response: Response, db: DbSession, now: Now
) -> GuestViewOut:
    """ "פיניתי", only from the browser that marked "חניתי כאן" (design 7.10 item 10)."""
    try:
        view = service.vacate(db, body.token, body.booking_id, body.device, now)
    except ApiError as error:
        raise _counting_failures(request, error) from None
    notifications.send_pending(db, now)
    _private(response)
    return _view_out(view)
