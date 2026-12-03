"""Chat notifications through incoming webhooks: Slack, Matrix (a hookshot generic webhook) and
Zulip (its Slack-compatible ``slack_incoming`` integration).

Messages are written once in Markdown-ish form with ``[text](url)`` links; each kind gets its
own markup.
"""

from __future__ import annotations

import html
import re

from jigworks.adapters.http import Http, call, urllib_http
from jigworks.home import NotifyConfig, resolve_secret

LINK = re.compile(r"\[([^\]]+)\]\(([^)\s]+)\)")
CODE = re.compile(r"`([^`]+)`")
BOLD = re.compile(r"\*\*([^*]+)\*\*")


def to_slack(text: str) -> str:
    """Slack mrkdwn: ``<url|text>`` links, ``*bold*``."""
    out = text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
    out = LINK.sub(lambda m: f"<{m.group(2)}|{m.group(1)}>", out)
    return BOLD.sub(r"*\1*", out)


def to_html(text: str) -> str:
    out = html.escape(text, quote=False)
    out = LINK.sub(lambda m: f'<a href="{html.escape(m.group(2))}">{m.group(1)}</a>', out)
    out = CODE.sub(r"<code>\1</code>", out)
    out = BOLD.sub(r"<b>\1</b>", out)
    return out.replace("\n", "<br>")


def payload(kind: str, text: str) -> dict[str, str]:
    if kind == "matrix":  # hookshot: "text" is the plain body, "html" the formatted one
        return {"text": LINK.sub(r"\1 (\2)", text), "html": to_html(text)}
    return {"text": to_slack(text)}  # slack, and zulip's slack_incoming endpoint


def send(target: NotifyConfig, text: str, http: Http | None = None) -> None:
    url = resolve_secret(target.url)
    if not url:
        raise ValueError(
            f"notify ({target.kind}): url is not set (or its environment variable is empty)"
        )
    call(http or urllib_http, "POST", url, {}, payload(target.kind, text))
