from fastapi import APIRouter, FastAPI

from app.api import (
    admin,
    admin_activity,
    admin_building,
    admin_maps,
    admin_spots,
    auth,
    availability,
    bookings,
    guests,
    health,
    internal,
    join,
    me,
    notifications,
    occupied,
    parking_requests,
    search,
    system,
)
from app.errors import install_error_handlers

API_PREFIX = "/api"


def create_app() -> FastAPI:
    app = FastAPI(
        title="parking-api",
        version="0.1.0",
        openapi_url=f"{API_PREFIX}/openapi.json",
        docs_url=f"{API_PREFIX}/docs",
        redoc_url=None,
    )
    install_error_handlers(app)
    api = APIRouter(prefix=API_PREFIX)
    api.include_router(health.router)
    api.include_router(auth.router)
    api.include_router(me.router)
    api.include_router(join.router)
    api.include_router(admin.router)
    api.include_router(admin_activity.router)
    api.include_router(admin_building.router)
    api.include_router(admin_spots.router)
    api.include_router(admin_maps.router)
    api.include_router(availability.router)
    api.include_router(search.router)
    api.include_router(bookings.router)
    api.include_router(bookings.spots_router)
    api.include_router(bookings.admin_router)
    api.include_router(notifications.router)
    api.include_router(notifications.profile_router)
    api.include_router(occupied.router)
    api.include_router(parking_requests.router)
    api.include_router(guests.router)
    api.include_router(guests.admin_router)
    api.include_router(guests.public_router)
    api.include_router(system.router)
    api.include_router(internal.router)
    app.include_router(api)
    return app


app = create_app()
