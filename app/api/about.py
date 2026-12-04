# valet — Copyright (C) 2026 Gaash
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU Affero General Public License as published
# by the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version. See <https://www.gnu.org/licenses/>.
#
# Additional terms under Section 7(b): see the NOTICE file.

"""The license, the credit and where the source code is (GNU AGPL sections 5(d) and 13,
and the NOTICE file).

Everyone who uses the service over the network may get its source. The web app's
"about" screen shows these, without logging in. A modified copy that runs as a service
sets SOURCE_CODE_URL to its own source. The credit to the original stays as it is.
"""

from fastapi import APIRouter
from pydantic import BaseModel

from app import __license__, __version__
from app.config import get_settings

router = APIRouter(tags=["about"])

ATTRIBUTION = "Based on valet-api by gaashg"
ORIGINAL_REPOSITORY = "https://github.com/gaashg/valet-api"


class AboutOut(BaseModel):
    name: str
    version: str
    license: str  # an SPDX identifier
    source_url: str  # the source of the code that runs here
    attribution: str
    original_repository: str


@router.get("/about", response_model=AboutOut)
def about() -> AboutOut:
    return AboutOut(
        name="valet-api",
        version=__version__,
        license=__license__,
        source_url=get_settings().source_code_url,
        attribution=ATTRIBUTION,
        original_repository=ORIGINAL_REPOSITORY,
    )
