# valet — Copyright (C) 2026 Gaash
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU Affero General Public License as published
# by the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version. See <https://www.gnu.org/licenses/>.
#
# Additional terms under Section 7(b): see the NOTICE file.

"""A mailer that keeps emails in memory, for app.dependency_overrides[get_mailer]."""

from app.mail.templates import RenderedEmail


class FakeMailer:
    def __init__(self) -> None:
        self.sent: list[tuple[str, RenderedEmail]] = []
        self.broken = False

    def send(self, to: str, email: RenderedEmail) -> None:
        if self.broken:
            raise TimeoutError("smtp")
        self.sent.append((to, email))
