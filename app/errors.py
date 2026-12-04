# valet — Copyright (C) 2026 Gaash
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU Affero General Public License as published
# by the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version. See <https://www.gnu.org/licenses/>.
#
# Additional terms under Section 7(b): see the NOTICE file.

"""The error model (design 9.2): every error is a code and a Hebrew message."""

import logging

import sqlalchemy as sa
from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from app.strings import ERRORS

log = logging.getLogger(__name__)

# deadlock_detected and serialization_failure: PostgreSQL ended the transaction because
# of another one at the same moment. Nothing was saved, and the same request will
# probably work now (app/services/locking.py).
LOCK_CONFLICTS = frozenset({"40P01", "40001"})


class ErrorBody(BaseModel):
    code: str
    message: str


class ApiError(Exception):
    def __init__(self, status_code: int, code: str, *, headers: dict[str, str] | None = None):
        if code not in ERRORS:
            raise ValueError(f"unknown error code {code}")
        super().__init__(code)
        self.status_code = status_code
        self.code = code
        self.headers = headers

    def body(self) -> ErrorBody:
        return ErrorBody(code=self.code, message=ERRORS[self.code])


def unauthenticated() -> ApiError:
    return ApiError(401, "UNAUTHENTICATED", headers={"WWW-Authenticate": "Bearer"})


def error_responses(*statuses: int) -> dict[int | str, dict[str, object]]:
    """For route decorators, so the OpenAPI document shows the error shape."""
    return {status: {"model": ErrorBody} for status in statuses}


def install_error_handlers(app: FastAPI) -> None:
    @app.exception_handler(ApiError)
    async def _api_error(_: Request, error: ApiError) -> JSONResponse:
        return JSONResponse(
            error.body().model_dump(), status_code=error.status_code, headers=error.headers
        )

    @app.exception_handler(sa.exc.OperationalError)
    async def _lock_conflict(_: Request, error: sa.exc.OperationalError) -> JSONResponse:
        sqlstate = getattr(error.orig, "sqlstate", None)
        if sqlstate not in LOCK_CONFLICTS:
            raise error  # a real failure: the server error handler logs it, 500
        log.warning("lock conflict %s; the client may try again", sqlstate)
        body = ApiError(409, "TRY_AGAIN").body().model_dump()
        return JSONResponse(body, status_code=409)

    @app.exception_handler(RequestValidationError)
    async def _validation(_: Request, error: RequestValidationError) -> JSONResponse:
        # Field names only: input values may hold passwords or personal data.
        fields = [".".join(str(p) for p in e["loc"][1:]) for e in error.errors()]
        body = ApiError(422, "VALIDATION_ERROR").body().model_dump()
        return JSONResponse({**body, "fields": fields}, status_code=422)
