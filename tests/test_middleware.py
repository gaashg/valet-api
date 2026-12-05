# valet — Copyright (C) 2026 Gaash
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU Affero General Public License as published
# by the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version. See <https://www.gnu.org/licenses/>.
#
# Additional terms under Section 7(b): see the NOTICE file.

"""Security headers and the per-address limit on every route (design 6.2)."""

import asyncio
import logging

import pytest
from fastapi import FastAPI, Request, Response
from fastapi.testclient import TestClient

from app import middleware, ratelimit
from app.config import Settings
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

    @app.get("/api/broken/{token}")
    def broken(token: str) -> dict[str, str]:
        try:
            raise KeyError(f"row for dana.cohen@example.org, {token}")
        except KeyError as error:
            raise RuntimeError(f"failed for dana.cohen@example.org, {token}") from error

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
    other = client.get("/api/thing", headers={"x-real-ip": "198.51.100.7"})
    assert other.status_code == 200


def test_internal_routes_are_not_limited(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(middleware, "ALL_REQUESTS", RateLimiter(limit=1, window_seconds=300))
    client = TestClient(_app())
    assert [client.post("/api/internal/tick").status_code for _ in range(3)] == [200, 200, 200]


def test_an_unexpected_failure_is_a_json_500_with_the_headers(caplog) -> None:
    with caplog.at_level(logging.ERROR, logger="app.middleware"):
        response = TestClient(_app()).get("/api/broken/guest-token-123")
    assert response.status_code == 500
    assert response.json()["code"] == "INTERNAL_ERROR"
    assert response.headers["content-security-policy"].startswith("default-src 'none'")
    assert response.headers["x-content-type-options"] == "nosniff"
    # The types and the frames, so it can be debugged; never the message or the path.
    assert "unhandled RuntimeError from KeyError" in caplog.text
    assert "in broken" in caplog.text
    assert "example.org" not in caplog.text
    assert "guest-token-123" not in caplog.text


def test_cancellation_is_not_caught() -> None:
    async def cancelled(scope, receive, send) -> None:
        raise asyncio.CancelledError

    async def call() -> None:
        scope = {"type": "http", "path": "/api/thing", "headers": [], "client": ("1.2.3.4", 1)}
        await middleware.SecurityMiddleware(cancelled)(scope, None, None)

    with pytest.raises(asyncio.CancelledError):
        asyncio.run(call())


def test_the_frameworks_own_errors_use_the_error_model() -> None:
    client = TestClient(real_app)
    response = client.get("/api/nope")
    assert (response.status_code, response.json()["code"]) == (404, "NOT_FOUND")
    assert response.json()["message"]
    assert response.headers["cache-control"] == "no-store"

    response = client.delete("/api/health")
    assert (response.status_code, response.json()["code"]) == (405, "METHOD_NOT_ALLOWED")
    assert "GET" in response.headers["allow"]


# --- Which address counts (CR-20) ------------------------------------------------------

SPOOFED = {"x-forwarded-for": "198.51.100.1", "x-real-ip": "198.51.100.2"}


def _address(monkeypatch: pytest.MonkeyPatch, headers: dict[str, str], **settings: str) -> str:
    chosen = Settings(**settings)  # type: ignore[arg-type]
    monkeypatch.setattr(ratelimit, "get_settings", lambda: chosen)
    raw = [(name.encode(), value.encode()) for name, value in headers.items()]
    request = Request({"type": "http", "headers": raw, "client": ("192.0.2.7", 5000)})
    return ratelimit.client_address(request)


def test_off_vercel_the_socket_address_counts(monkeypatch: pytest.MonkeyPatch) -> None:
    assert _address(monkeypatch, SPOOFED, client_ip_header="", vercel="") == "192.0.2.7"


def test_on_vercel_its_own_header_counts(monkeypatch: pytest.MonkeyPatch) -> None:
    assert _address(monkeypatch, SPOOFED, client_ip_header="", vercel="1") == "198.51.100.2"
    chosen = {"client_ip_header": "x-vercel-forwarded-for", "vercel": "1"}
    headers = SPOOFED | {"x-vercel-forwarded-for": "203.0.113.3, 10.0.0.1"}
    assert _address(monkeypatch, headers, **chosen) == "203.0.113.3"
    # Without the header, the socket address.
    assert _address(monkeypatch, {}, client_ip_header="x-real-ip") == "192.0.2.7"
