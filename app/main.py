# valet — Copyright (C) 2026 Gaash
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU Affero General Public License as published
# by the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version. See <https://www.gnu.org/licenses/>.
#
# Additional terms under Section 7(b): see the NOTICE file.

from fastapi import APIRouter, Depends, FastAPI

from app import __license__, __version__
from app.api import (
    about,
    admin,
    admin_activity,
    admin_building,
    admin_maps,
    admin_spots,
    auth,
    availability,
    bookings,
    email_change,
    guests,
    health,
    internal,
    join,
    join_requests,
    me,
    notifications,
    occupied,
    parking_requests,
    search,
    system,
)
from app.api.prefix import API_PREFIX
from app.api.schema_gate import SchemaState, schema_gate
from app.api.watch import watch
from app.errors import install_error_handlers
from app.middleware import SecurityMiddleware
from app.timefloor import TimeFloorMiddleware


def create_app() -> FastAPI:
    app = FastAPI(
        title="parking-api",
        version=__version__,
        license_info={"name": __license__, "identifier": __license__},
        openapi_url=f"{API_PREFIX}/openapi.json",
        docs_url=f"{API_PREFIX}/docs",
        redoc_url=None,
    )
    install_error_handlers(app)
    app.add_middleware(TimeFloorMiddleware)
    app.add_middleware(SecurityMiddleware)  # added last: the outer one
    # While the database is behind the code, every route but health answers 503 (DR-9).
    app.state.schema = SchemaState()
    app.include_router(health.router, prefix=API_PREFIX)
    # Every refused or wrong request leaves a security event (DR-8).
    api = APIRouter(prefix=API_PREFIX, dependencies=[Depends(schema_gate), Depends(watch)])
    api.include_router(about.router)
    api.include_router(auth.router)
    api.include_router(me.router)
    api.include_router(email_change.router)
    api.include_router(join.router)
    api.include_router(join_requests.router)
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
