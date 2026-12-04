# valet — Copyright (C) 2026 Gaash
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU Affero General Public License as published
# by the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version. See <https://www.gnu.org/licenses/>.
#
# Additional terms under Section 7(b): see the NOTICE file.

"""The Telegram bot: sending messages and setting the webhook (design 10.1, 10.4).

The bot token is a secret: it is part of every API address, so addresses are never logged.
"""

from collections.abc import Sequence
from dataclasses import dataclass
from enum import StrEnum

import httpx

API_BASE = "https://api.telegram.org"
TIMEOUT_SECONDS = 5.0


class TelegramResult(StrEnum):
    SENT = "sent"
    GONE = "gone"  # the person blocked the bot or deleted the chat: unlink it
    FAILED = "failed"  # try again later


@dataclass(frozen=True)
class Button:
    text: str
    url: str


class TelegramBot:
    def __init__(
        self, token: str, username: str, transport: httpx.BaseTransport | None = None
    ) -> None:
        self.username = username
        self._client = httpx.Client(
            base_url=f"{API_BASE}/bot{token}", transport=transport, timeout=TIMEOUT_SECONDS
        )

    def link(self, start_token: str) -> str:
        """Opens the bot; "Start" then sends ``/start <start_token>``."""
        return f"https://t.me/{self.username}?start={start_token}"

    def send(
        self,
        chat_id: str,
        text: str,
        *,
        rows: Sequence[Sequence[Button]] = (),
        quiet: bool = False,
    ) -> TelegramResult:
        """``rows`` are rows of link buttons under the message."""
        body: dict = {"chat_id": chat_id, "text": text, "disable_notification": quiet}
        if any(rows):
            body["reply_markup"] = {
                "inline_keyboard": [
                    [{"text": b.text, "url": b.url} for b in row] for row in rows if row
                ]
            }
        try:
            response = self._client.post("/sendMessage", json=body)
        except httpx.HTTPError:
            return TelegramResult.FAILED
        if response.status_code == 403 or (
            response.status_code == 400 and "chat not found" in response.text.lower()
        ):
            return TelegramResult.GONE  # blocked by the person, or the chat is gone
        return TelegramResult.SENT if response.is_success else TelegramResult.FAILED

    def set_webhook(self, url: str, secret: str) -> bool:
        """Telegram sends updates to ``url``, with ``secret`` in a header (design 6.5)."""
        response = self._client.post(
            "/setWebhook",
            json={"url": url, "secret_token": secret, "allowed_updates": ["message"]},
        )
        return response.is_success and bool(response.json().get("ok"))
