# valet — Copyright (C) 2026 Gaash
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU Affero General Public License as published
# by the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version. See <https://www.gnu.org/licenses/>.
#
# Additional terms under Section 7(b): see the NOTICE file.

"""An in-memory Supabase Storage, behind httpx.MockTransport.

It knows only the endpoints app.storage calls, and records every request.
"""

import json
from dataclasses import dataclass, field

import httpx

from app.storage import StorageClient

BASE_URL = "https://storage.test/storage/v1"
SECRET_KEY = "sb_secret_test"


@dataclass
class FakeStorage:
    bucket: str = "parking-maps"
    objects: dict[str, tuple[bytes, str]] = field(default_factory=dict)
    buckets: set[str] = field(default_factory=set)
    calls: list[httpx.Request] = field(default_factory=list)
    fail_with: int | None = None  # answer every call with this status

    def client(self) -> StorageClient:
        return StorageClient(
            BASE_URL, SECRET_KEY, self.bucket, transport=httpx.MockTransport(self._handle)
        )

    def _handle(self, request: httpx.Request) -> httpx.Response:
        self.calls.append(request)
        if self.fail_with:
            return httpx.Response(self.fail_with, json={"error": "fail"})
        if request.headers.get("apikey") != SECRET_KEY:
            return httpx.Response(401, json={"error": "no key"})
        path = request.url.path.removeprefix("/storage/v1")
        body = (
            json.loads(request.content)
            if request.content and path.startswith(("/bucket", f"/object/sign/{self.bucket}"))
            else None
        )
        if request.method == "POST" and path == "/bucket":
            assert body is not None
            if body["id"] in self.buckets:
                return httpx.Response(400, json={"error": "Duplicate"})
            assert body["public"] is False
            self.buckets.add(body["id"])
            return httpx.Response(200, json={"name": body["id"]})
        if request.method == "POST" and path.startswith(f"/object/sign/{self.bucket}"):
            assert body is not None
            signed = [
                {"path": p, "signedURL": f"/object/sign/{self.bucket}/{p}?token=t", "error": None}
                if p in self.objects
                else {"path": p, "signedURL": None, "error": "Either the object does not exist"}
                for p in body["paths"]
            ]
            return httpx.Response(200, json=signed)
        prefix = f"/object/{self.bucket}"
        if request.method == "POST" and path.startswith(prefix + "/"):
            key = path.removeprefix(prefix + "/")
            self.objects[key] = (request.content, request.headers["content-type"])
            return httpx.Response(200, json={"Key": f"{self.bucket}/{key}"})
        if request.method == "DELETE" and path == prefix:
            for key in json.loads(request.content)["prefixes"]:
                self.objects.pop(key, None)
            return httpx.Response(200, json=[])
        return httpx.Response(404, json={"error": "not found"})
