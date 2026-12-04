# valet — Copyright (C) 2026 Gaash
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU Affero General Public License as published
# by the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version. See <https://www.gnu.org/licenses/>.
#
# Additional terms under Section 7(b): see the NOTICE file.

"""Email rendering and the Gmail sender, without the network."""

import smtplib
from typing import Any, ClassVar

import pytest

from app.mail.sender import (
    SMTP_HOST,
    SMTP_PORT,
    GmailMailer,
    MailNotConfigured,
    UnconfiguredMailer,
    batch,
    get_mailer,
)
from app.mail.templates import render

LINK = "https://app.test.invalid/auth/confirm?token_hash=abc&type=signup"


def test_render_signup() -> None:
    email = render("signup", link=LINK, code="123456")
    assert "שכנייה" in email.subject
    assert LINK in email.text
    assert "123456" in email.text
    assert 'dir="rtl"' in email.html
    assert 'href="https://app.test.invalid/auth/confirm?token_hash=abc&amp;type=signup"' in (
        email.html
    )


def test_render_escapes_values_in_html() -> None:
    email = render("building_invite", building="<b>X</b>", link=LINK)
    assert "<b>" not in email.html
    assert "&lt;b&gt;" in email.html
    assert "<b>X</b>" in email.subject  # plain text stays as it is


def test_every_template_renders() -> None:
    values = {"link": LINK, "code": "123456", "building": "Building 5"}
    for kind in ("signup", "magiclink", "recovery", "reauthentication", "building_invite"):
        email = render(kind, **values)
        assert email.subject
        assert email.text
        assert email.html


def test_gmail_message_headers() -> None:
    mailer = GmailMailer("system@gmail.com", "app-password", "Shcheniya")
    message = mailer.build("dana@example.org", render("signup", link=LINK, code="1"))
    assert message["To"] == "dana@example.org"
    assert "system@gmail.com" in message["From"]
    assert [part.get_content_type() for part in message.iter_parts()] == [
        "text/plain",
        "text/html",
    ]


class FakeSMTP:
    instances: ClassVar[list["FakeSMTP"]] = []

    def __init__(self, host: str, port: int, **kwargs: Any) -> None:
        self.host, self.port, self.kwargs = host, port, kwargs
        self.logged_in: tuple[str, str] | None = None
        self.sent: list[Any] = []
        self.dropped = False
        self.closed = False
        FakeSMTP.instances.append(self)

    def __enter__(self) -> "FakeSMTP":
        return self

    def __exit__(self, *_: object) -> None:
        pass

    def login(self, user: str, password: str) -> None:
        self.logged_in = (user, password)

    def send_message(self, message: Any) -> None:
        if self.dropped:
            raise smtplib.SMTPServerDisconnected("idle")
        self.sent.append(message)

    def quit(self) -> None:
        self.closed = True

    def close(self) -> None:
        self.closed = True


def test_gmail_send_uses_tls_and_short_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    FakeSMTP.instances.clear()
    monkeypatch.setattr(smtplib, "SMTP_SSL", FakeSMTP)
    GmailMailer("system@gmail.com", "pw", "Shcheniya").send(
        "dana@example.org", render("magiclink", link=LINK, code="1")
    )
    [smtp] = FakeSMTP.instances
    assert (smtp.host, smtp.port) == (SMTP_HOST, SMTP_PORT)
    assert smtp.kwargs["timeout"] <= 3
    assert smtp.kwargs["context"] is not None
    assert smtp.logged_in == ("system@gmail.com", "pw")
    assert len(smtp.sent) == 1


def test_a_session_logs_in_once_for_many_emails(monkeypatch: pytest.MonkeyPatch) -> None:
    FakeSMTP.instances.clear()
    monkeypatch.setattr(smtplib, "SMTP_SSL", FakeSMTP)
    mailer = GmailMailer("system@gmail.com", "pw", "Shcheniya")
    email = render("magiclink", link=LINK, code="1")
    with batch(mailer):
        mailer.send("dana@example.org", email)
        mailer.send("avi@example.org", email)
        FakeSMTP.instances[0].dropped = True  # Gmail closed the idle connection
        mailer.send("noa@example.org", email)
    first, second = FakeSMTP.instances
    assert (len(first.sent), len(second.sent)) == (2, 1)
    assert second.closed  # the session ends with the batch
    mailer.send("dana@example.org", email)  # outside a session: its own login
    assert len(FakeSMTP.instances) == 3


def test_batch_works_with_any_mailer() -> None:
    with batch(UnconfiguredMailer()):
        pass


def test_without_gmail_settings_sending_fails() -> None:
    get_mailer.cache_clear()
    mailer = get_mailer()  # tests set GMAIL_* to empty
    assert isinstance(mailer, UnconfiguredMailer)
    with pytest.raises(MailNotConfigured):
        mailer.send("dana@example.org", render("signup", link=LINK, code="1"))
