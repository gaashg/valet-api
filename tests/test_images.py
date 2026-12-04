# valet — Copyright (C) 2026 Gaash
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU Affero General Public License as published
# by the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version. See <https://www.gnu.org/licenses/>.
#
# Additional terms under Section 7(b): see the NOTICE file.

"""The plan image check reads the type and size from the file's own bytes."""

import pytest

from app.errors import ApiError
from app.services.maps import inspect_image
from tests import images


@pytest.mark.parametrize(
    ("data", "content_type"),
    [
        (images.png(1200, 800), "image/png"),
        (images.jpeg(1200, 800), "image/jpeg"),
        (images.jpeg(1200, 800, progressive=True), "image/jpeg"),
        (images.webp_lossy(1200, 800), "image/webp"),
        (images.webp_lossless(1200, 800), "image/webp"),
        (images.webp_extended(1200, 800), "image/webp"),
    ],
)
def test_reads_type_and_size(data: bytes, content_type: str) -> None:
    info = inspect_image(data)
    assert (info.content_type, info.width, info.height) == (content_type, 1200, 800)


@pytest.mark.parametrize(
    "data",
    [
        b"",
        b"<svg xmlns='http://www.w3.org/2000/svg'/>",  # SVG can carry scripts
        b"GIF89a" + b"\x00" * 40,
        b"%PDF-1.7" + b"\x00" * 40,
        images.png(1200, 800)[:20],  # cut off
        images.jpeg(1200, 800)[:12],
        images.png(50, 800),  # too small to mark spots on
        images.png(20_000, 800),  # too large
    ],
)
def test_rejects_other_files(data: bytes) -> None:
    with pytest.raises(ApiError) as error:
        inspect_image(data)
    assert error.value.code == "IMAGE_INVALID"
