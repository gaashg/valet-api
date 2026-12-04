# valet — Copyright (C) 2026 Gaash
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU Affero General Public License as published
# by the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version. See <https://www.gnu.org/licenses/>.
#
# Additional terms under Section 7(b): see the NOTICE file.

"""Column types that encrypt on write and decrypt on read (design 5.4).

The context string ("<table>.<field>") is bound into every ciphertext. Renaming a context
makes existing values unreadable, so contexts are fixed once data exists, even if the
Python attribute or the column is renamed.

JSON values are not change-tracked in place: assign a new list or dict to save a change.
"""

from typing import Any

import sqlalchemy as sa
from sqlalchemy.engine import Dialect
from sqlalchemy.types import TypeDecorator

from app.security.runtime import get_field_cipher


class EncryptedText(TypeDecorator[str]):
    impl = sa.LargeBinary
    cache_ok = True

    def __init__(self, context: str) -> None:
        super().__init__()
        self.context = context

    def process_bind_param(self, value: str | None, dialect: Dialect) -> bytes | None:
        if value is None:
            return None
        return get_field_cipher().encrypt_str(value, context=self.context)

    def process_result_value(self, value: bytes | None, dialect: Dialect) -> str | None:
        if value is None:
            return None
        return get_field_cipher().decrypt_str(bytes(value), context=self.context)


class EncryptedJSON(TypeDecorator[Any]):
    impl = sa.LargeBinary
    cache_ok = True

    def __init__(self, context: str) -> None:
        super().__init__()
        self.context = context

    def process_bind_param(self, value: Any, dialect: Dialect) -> bytes | None:
        if value is None:
            return None
        return get_field_cipher().encrypt_json(value, context=self.context)

    def process_result_value(self, value: bytes | None, dialect: Dialect) -> Any:
        if value is None:
            return None
        return get_field_cipher().decrypt_json(bytes(value), context=self.context)
