# valet — Copyright (C) 2026 Gaash
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU Affero General Public License as published
# by the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version. See <https://www.gnu.org/licenses/>.
#
# Additional terms under Section 7(b): see the NOTICE file.

"""Security headers and the per-address limit on every route (design 6.2)."""

import pytest
from fastapi import FastAPI, Response
from fastapi.testclient import TestClient

from app import middleware
from app.errors import install_error_handlers
from app.main import app as real_app
from app.ratelimit import RateLimiter


def _app() -> FastAPI:
    app = FastAPI(docs_url="/api/docs")
    install_error_handlers(app)
    app.add_middleware(middleware.SecurityMiddleware)

    @app.get("/api/thing")
    def thing() -> dict[str, str]:
        return {"ok": "yes"}

    @app.get("/api/cached")
    def cached(response: Response) -> dict[str, str]:
        response.headers["Cache-Control"] = "private, max-age=60"
        return {"ok": "yes"}

    @app.post("/api/internal/tick")
    def tick() -> dict[str, str]:
        return {"ok": "yes"}

    return app


def test_every_api_response_gets_the_security_headers() -> None:
    response = TestClient(real_app).get("/api/health")
    assert response.headers["x-content-type-options"] == "nosniff"
    assert response.headers["x-frame-options"] == "DENY"
    assert response.headers["referrer-policy"] == "no-referrer"
    assert response.headers["strict-transport-security"].startswith("max-age=")
    assert (
        response.headers["content-security-policy"] == "default-src 'none'; frame-ancestors 'none'"
    )
    assert response.headers["cache-control"] == "no-store"


def test_errors_get_them_too() -> None:
    response = TestClient(real_app).get("/api/me")
    assert response.status_code == 401
    assert response.headers["content-security-policy"].startswith("default-src 'none'")
    assert response.headers["cache-control"] == "no-store"


def test_a_route_keeps_its_own_cache_header() -> None:
    response = TestClient(_app()).get("/api/cached")
    assert response.headers["cache-control"] == "private, max-age=60"
    assert response.headers["x-content-type-options"] == "nosniff"


def test_the_docs_keep_their_own_script_rules() -> None:
    response = TestClient(_app()).get("/api/docs")
    assert response.status_code == 200
    assert "content-security-policy" not in response.headers
    assert response.headers["x-content-type-options"] == "nosniff"


def test_too_many_requests_from_one_address(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(middleware, "ALL_REQUESTS", RateLimiter(limit=3, window_seconds=300))
    client = TestClient(_app())
    assert [client.get("/api/thing").status_code for _ in range(3)] == [200, 200, 200]
    blocked = client.get("/api/thing")
    assert blocked.status_code == 429
    assert blocked.json()["code"] == "RATE_LIMITED"
    assert blocked.headers["retry-after"] == "300"
    assert blocked.headers["x-content-type-options"] == "nosniff"
    # Another address isn't affected.
    other = client.get("/api/thing", headers={"x-forwarded-for": "198.51.100.7"})
    assert other.status_code == 200


def test_internal_routes_are_not_limited(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(middleware, "ALL_REQUESTS", RateLimiter(limit=1, window_seconds=300))
    client = TestClient(_app())
    assert [client.post("/api/internal/tick").status_code for _ in range(3)] == [200, 200, 200]
