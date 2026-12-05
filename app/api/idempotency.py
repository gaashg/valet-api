# valet — Copyright (C) 2026 Gaash
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU Affero General Public License as published
# by the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version. See <https://www.gnu.org/licenses/>.
#
# Additional terms under Section 7(b): see the NOTICE file.

"""The ``Idempotency-Key`` header (web CR-4).

A client whose answer was lost sends the same request again, with the same key. The
routes that create bookings or requests store the key's hash on the rows they make, and
a repeat answers with those rows instead of making new ones. The hash takes in the
caller's id, so one person's key never finds another person's rows. The client picks a
new key for each new attempt: a repeat answers with the first result, whatever its body.
"""

import hashlib
import uuid
from typing import Annotated

from fastapi import Depends, Header

from app.auth.access import ActiveMember


def client_key(
    member: ActiveMember,
    idempotency_key: Annotated[
        uuid.UUID | None,
        Header(description="A new UUID per attempt. A repeat answers with the first result."),
    ] = None,
) -> bytes | None:
    if idempotency_key is None:
        return None
    return hashlib.sha256(member.user_id.bytes + idempotency_key.bytes).digest()


ClientKey = Annotated[bytes | None, Depends(client_key)]
