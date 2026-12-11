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

import re
import smtplib
import ssl
import threading
from collections.abc import Iterator
from contextlib import AbstractContextManager, contextmanager, nullcontext, suppress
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
        # One mailer serves every request thread, so a batch's connection is per thread.
        self._local = threading.local()

    def build(self, to: str, email: RenderedEmail) -> EmailMessage:
        message = EmailMessage()
        message["From"] = formataddr((self._from_name, self._address))
        message["To"] = to
        message["Subject"] = email.subject
        message["Message-ID"] = make_msgid(domain=self._address.rpartition("@")[2])
        message.set_content(email.text)
        message.add_alternative(email.html, subtype="html")
        return message

    def _connect(self) -> smtplib.SMTP_SSL:
        context = ssl.create_default_context()
        smtp = smtplib.SMTP_SSL(SMTP_HOST, SMTP_PORT, timeout=SMTP_TIMEOUT_SECONDS, context=context)
        try:
            # AUTH LOGIN, not smtplib's PLAIN: Gmail answers a refused PLAIN login by
            # hanging up (SMTPServerDisconnected), which hides why; LOGIN gets the reply.
            smtp.ehlo()
            smtp.user, smtp.password = self._address, self._password
            smtp.auth("LOGIN", smtp.auth_login, initial_response_ok=False)
        except BaseException:
            smtp.close()
            raise
        return smtp

    @contextmanager
    def session(self) -> Iterator[None]:
        """Sends inside share one login, opened at the first send (CR-7). Gmail limits
        logins, and each one costs a TLS handshake."""
        if getattr(self._local, "open", False):  # already inside one
            yield
            return
        self._local.open = True
        try:
            yield
        finally:
            self._local.open = False
            smtp, self._local.smtp = getattr(self._local, "smtp", None), None
            if smtp is not None:
                with suppress(Exception):
                    smtp.quit()

    def send(self, to: str, email: RenderedEmail) -> None:
        message = self.build(to, email)
        if not getattr(self._local, "open", False):
            with self._connect() as smtp:
                smtp.send_message(message)
            return
        smtp = getattr(self._local, "smtp", None)
        if smtp is not None:
            try:
                smtp.send_message(message)
                return
            except smtplib.SMTPServerDisconnected:  # idle too long; log in again once
                self._local.smtp = None
        self._local.smtp = smtp = self._connect()
        try:
            smtp.send_message(message)
        except BaseException:
            self._local.smtp = None
            with suppress(Exception):
                smtp.close()
            raise


class UnconfiguredMailer:
    """Stands in when Gmail isn't set up (local development), and fails every send."""

    def send(self, to: str, email: RenderedEmail) -> None:
        raise MailNotConfigured("GMAIL_ADDRESS and GMAIL_APP_PASSWORD are not set")


def batch(mailer: Mailer) -> AbstractContextManager[None]:
    """One login for several emails, where the mailer keeps a connection."""
    session = getattr(mailer, "session", None)
    return session() if session is not None else nullcontext()


@cache
def get_mailer() -> Mailer:
    """A FastAPI dependency, so tests can swap in a fake."""
    settings = get_settings()
    password = settings.gmail_app_password.get_secret_value() if settings.gmail_app_password else ""
    if not settings.gmail_address or not password:
        return UnconfiguredMailer()
    # Google shows app passwords in groups of four, with spaces; a paste can add a newline.
    return GmailMailer(
        settings.gmail_address.strip(), "".join(password.split()), settings.mail_from_name
    )


_STATUS = re.compile(r"\d\.\d{1,3}\.\d{1,3}")


def failure(error: BaseException) -> str:
    """A failed send, for the log: the exception's type, and for an SMTP reply its code
    and status (such as "535 5.7.8", a refused login). Never the reply's text, which can
    name the address."""
    if isinstance(error, smtplib.SMTPResponseException):
        raw = error.smtp_error
        text = raw.decode(errors="replace") if isinstance(raw, bytes) else str(raw)
        status = _STATUS.match(text)
        return " ".join(
            [type(error).__name__, str(error.smtp_code), *([status.group()] if status else [])]
        )
    return type(error).__name__
