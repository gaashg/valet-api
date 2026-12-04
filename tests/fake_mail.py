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
