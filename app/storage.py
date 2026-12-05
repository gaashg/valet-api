# valet — Copyright (C) 2026 Gaash
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU Affero General Public License as published
# by the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version. See <https://www.gnu.org/licenses/>.
#
# Additional terms under Section 7(b): see the NOTICE file.

"""Supabase Storage, for the parking-lot plans (design 4.1, 5.1).

The bucket is private. The browser gets an image only through a signed link that
expires. Like Supabase Auth, the secret key goes only in the ``apikey`` header.
"""

from functools import cache

import httpx

from app.config import get_settings

TIMEOUT_SECONDS = 15.0
SIGNED_URL_SECONDS = 10 * 60  # design 6.2: every plan link, the admin's and the guest's
MAX_IMAGE_BYTES = 4 * 1024 * 1024  # Vercel functions accept bodies up to 4.5 MB
IMAGE_TYPES = ("image/png", "image/jpeg", "image/webp")


class StorageUnavailable(Exception):
    """Storage did not answer, or answered with an error. Never carries file data."""

    def __init__(self, status_code: int | None = None) -> None:
        super().__init__(f"storage error {status_code}")
        self.status_code = status_code


class StorageClient:
    def __init__(
        self,
        base_url: str,
        secret_key: str,
        bucket: str,
        *,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        self.bucket = bucket
        self._base_url = base_url.rstrip("/")
        self._http = httpx.Client(
            base_url=self._base_url,
            headers={"apikey": secret_key},
            timeout=TIMEOUT_SECONDS,
            transport=transport,
        )

    def _call(self, method: str, path: str, **kwargs: object) -> httpx.Response:
        try:
            response = self._http.request(method, path, **kwargs)  # type: ignore[arg-type]
        except httpx.HTTPError:
            raise StorageUnavailable from None
        if response.status_code >= 400:
            raise StorageUnavailable(response.status_code)
        return response

    def create_bucket(self) -> bool:
        """Create the private bucket. False if it already exists."""
        try:
            self._call(
                "POST",
                "/bucket",
                json={
                    "id": self.bucket,
                    "name": self.bucket,
                    "public": False,
                    "file_size_limit": MAX_IMAGE_BYTES,
                    "allowed_mime_types": list(IMAGE_TYPES),
                },
            )
        except StorageUnavailable as error:
            if error.status_code in (400, 409):  # Supabase answers 400 or 409 for "exists"
                return False
            raise
        return True

    def upload(self, path: str, data: bytes, content_type: str) -> None:
        self._call(
            "POST",
            f"/object/{self.bucket}/{path}",
            content=data,
            headers={"Content-Type": content_type, "x-upsert": "true"},
        )

    def delete(self, paths: list[str]) -> None:
        if paths:
            self._call("DELETE", f"/object/{self.bucket}", json={"prefixes": paths})

    def signed_urls(self, paths: list[str], seconds: int = SIGNED_URL_SECONDS) -> dict[str, str]:
        """Links that expire after ``seconds`` (an hour), by path. One request for all."""
        if not paths:
            return {}
        response = self._call(
            "POST",
            f"/object/sign/{self.bucket}",
            json={"expiresIn": seconds, "paths": paths},
        )
        links = {}
        for item in response.json():
            if item.get("signedURL") and not item.get("error"):
                links[item["path"]] = f"{self._base_url}{item['signedURL']}"
        return links


@cache
def get_storage() -> StorageClient:
    settings = get_settings()
    if settings.supabase_url is None or settings.supabase_secret_key is None:
        raise RuntimeError("SUPABASE_URL and SUPABASE_SECRET_KEY are required")
    return StorageClient(
        f"{settings.supabase_url.rstrip('/')}/storage/v1",
        settings.supabase_secret_key.get_secret_value(),
        settings.storage_bucket,
    )
