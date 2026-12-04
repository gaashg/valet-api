# valet — Copyright (C) 2026 Gaash
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU Affero General Public License as published
# by the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version. See <https://www.gnu.org/licenses/>.
#
# Additional terms under Section 7(b): see the NOTICE file.

"""The configured channels. A channel without settings is off (``None``)."""

from dataclasses import dataclass
from functools import cache

from app.config import get_settings
from app.mail.sender import Mailer, get_mailer
from app.notify.telegram import TelegramBot
from app.notify.webpush import PushSender, VapidKeys


@dataclass
class Channels:
    push: PushSender | None
    telegram: TelegramBot | None
    mailer: Mailer


@cache
def get_channels() -> Channels:
    """Tests replace this with fakes (``tests/fake_channels.py``)."""
    settings = get_settings()
    push = None
    if settings.vapid_private_key and settings.vapid_subject:
        keys = VapidKeys.from_private(
            settings.vapid_private_key.get_secret_value(), settings.vapid_subject
        )
        push = PushSender(keys)
    telegram = None
    if settings.telegram_bot_token and settings.telegram_bot_username:
        telegram = TelegramBot(
            settings.telegram_bot_token.get_secret_value(), settings.telegram_bot_username
        )
    return Channels(push=push, telegram=telegram, mailer=get_mailer())
