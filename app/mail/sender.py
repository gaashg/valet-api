# valet — Copyright (C) 2026 Gaash
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU Affero General Public License as published
# by the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version. See <https://www.gnu.org/licenses/>.
#
# Additional terms under Section 7(b): see the NOTICE file.

"""Sending email through Gmail SMTP with an app password (design 6.4, item 4).

Sending is synchronous and quick: the Send Email hook has to answer Supabase within
5 seconds, so every network step has a short timeout.
"""

import smtplib
import ssl
from email.message import EmailMessage
from email.utils import formataddr, make_msgid
from functools import cache
from typing import Protocol

from app.config import get_settings
from app.mail.templates import RenderedEmail

SMTP_HOST = "smtp.gmail.com"
SMTP_PORT = 465
SMTP_TIMEOUT_SECONDS = 3.0


class MailNotConfigured(Exception):
    pass


class Mailer(Protocol):
    def send(self, to: str, email: RenderedEmail) -> None: ...


class GmailMailer:
    def __init__(self, address: str, app_password: str, from_name: str) -> None:
        self._address = address
        self._password = app_password
        self._from_name = from_name

    def build(self, to: str, email: RenderedEmail) -> EmailMessage:
        message = EmailMessage()
        message["From"] = formataddr((self._from_name, self._address))
        message["To"] = to
        message["Subject"] = email.subject
        message["Message-ID"] = make_msgid(domain=self._address.rpartition("@")[2])
        message.set_content(email.text)
        message.add_alternative(email.html, subtype="html")
        return message

    def send(self, to: str, email: RenderedEmail) -> None:
        context = ssl.create_default_context()
        with smtplib.SMTP_SSL(
            SMTP_HOST, SMTP_PORT, timeout=SMTP_TIMEOUT_SECONDS, context=context
        ) as smtp:
            smtp.login(self._address, self._password)
            smtp.send_message(self.build(to, email))


class UnconfiguredMailer:
    """Stands in when Gmail isn't set up (local development), and fails every send."""

    def send(self, to: str, email: RenderedEmail) -> None:
        raise MailNotConfigured("GMAIL_ADDRESS and GMAIL_APP_PASSWORD are not set")


@cache
def get_mailer() -> Mailer:
    """A FastAPI dependency, so tests can swap in a fake."""
    settings = get_settings()
    password = settings.gmail_app_password.get_secret_value() if settings.gmail_app_password else ""
    if not settings.gmail_address or not password:
        return UnconfiguredMailer()
    # Google shows app passwords in groups of four, with spaces.
    return GmailMailer(settings.gmail_address, password.replace(" ", ""), settings.mail_from_name)
