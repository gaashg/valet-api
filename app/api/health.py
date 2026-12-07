# valet — Copyright (C) 2026 Gaash
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU Affero General Public License as published
# by the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version. See <https://www.gnu.org/licenses/>.
#
# Additional terms under Section 7(b): see the NOTICE file.

from typing import Literal

from fastapi import APIRouter, Request
from pydantic import BaseModel

router = APIRouter(tags=["health"])


class HealthResponse(BaseModel):
    # "maintenance": the last check found the database behind the code (DR-9).
    status: Literal["ok", "maintenance"]


@router.get("/health", response_model=HealthResponse)
def health(request: Request) -> HealthResponse:
    """Liveness. It does not touch the database or reveal configuration: it only says
    whether the last schema check (``app/api/schema_gate.py``) found the database behind."""
    behind = request.app.state.schema.behind
    return HealthResponse(status="maintenance" if behind else "ok")
