# valet — Copyright (C) 2026 Gaash
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU Affero General Public License as published
# by the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version. See <https://www.gnu.org/licenses/>.
#
# Additional terms under Section 7(b): see the NOTICE file.

"""The license and the way to the source code are public (GNU AGPL section 13)."""

from fastapi.testclient import TestClient

from app.main import app


def test_about_names_the_license_the_credit_and_the_source() -> None:
    response = TestClient(app).get("/api/about")
    assert response.status_code == 200
    assert response.json() == {
        "name": "valet-api",
        "version": "0.1.0",
        "license": "AGPL-3.0-or-later",
        "source_url": "https://github.com/gaashg/valet-api",
        "attribution": "Based on valet-api by gaashg",
        "original_repository": "https://github.com/gaashg/valet-api",
    }


def test_the_api_document_names_the_license() -> None:
    info = TestClient(app).get("/api/openapi.json").json()["info"]
    assert info["license"] == {"name": "AGPL-3.0-or-later", "identifier": "AGPL-3.0-or-later"}
