"""Rendering the emails in app.strings.EMAILS as plain text plus right-to-left HTML."""

import html
from dataclasses import dataclass

from app.strings import EMAILS


@dataclass(frozen=True)
class RenderedEmail:
    subject: str
    text: str
    html: str


def render(kind: str, **values: str) -> RenderedEmail:
    template = EMAILS[kind]
    subject = template["subject"].format(**values)
    text = template["body"].format(**values)
    # Hebrew reads right to left; without dir="rtl" mail apps align it to the left.
    escaped = {k: html.escape(v) for k, v in values.items()}
    if "link" in values:
        escaped["link"] = f'<a href="{html.escape(values["link"])}">{escaped["link"]}</a>'
    paragraphs = template["body"].format(**escaped).split("\n\n")
    body = "".join(f"<p>{p.replace(chr(10), '<br>')}</p>" for p in paragraphs)
    return RenderedEmail(
        subject=subject,
        text=text,
        html=f'<!doctype html><html dir="rtl" lang="he"><body dir="rtl">{body}</body></html>',
    )
