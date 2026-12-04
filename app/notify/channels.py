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
