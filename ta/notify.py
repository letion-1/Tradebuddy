"""Push channels: Telegram, email (SMTP), WhatsApp (Meta Cloud API). Each is skipped if not configured."""
from __future__ import annotations

import logging
import smtplib
from email.message import EmailMessage

import requests

from .config import env
from .models import Alert

log = logging.getLogger("notify")


def _text(a: Alert, url: str | None) -> str:
    lines = [f"[{a.market.upper()}] {a.headline}  (score {a.score:.0f})", "", a.summary, ""]
    if a.evidence:
        lines.append("Evidence:")
        lines += [f"+ {e.text}" for e in a.evidence[:5]]
    if a.conflicts:
        lines.append("Against:")
        lines += [f"- {e.text}" for e in a.conflicts[:4]]
    lines.append("")
    lines.append(f"{a.detected_at[:16].replace('T', ' ')} UTC"
                 + (f" | data delayed ~{a.data_delay_min} min" if a.data_delay_min else ""))
    if url and a.id:
        lines.append(f"{url.rstrip('/')}/#alert-{a.id}")
    return "\n".join(lines)


def telegram(text: str, buttons: list[list[tuple[str, str]]] | None = None) -> bool:
    """Send a message. buttons: rows of (label, callback_data or https link) shown as
    tap buttons under the message."""
    token, chat = env("TELEGRAM_BOT_TOKEN"), env("TELEGRAM_CHAT_ID")
    if not (token and chat):
        return False
    body = {"chat_id": chat, "text": text[:4000], "disable_web_page_preview": True}
    if buttons:
        body["reply_markup"] = {"inline_keyboard": [[{"text": t, "url" if d.startswith("https://") else "callback_data": d} for t, d in row]
                                                    for row in buttons]}
    r = requests.post(f"https://api.telegram.org/bot{token}/sendMessage", json=body, timeout=15)
    r.raise_for_status()
    return True


def email(subject: str, text: str) -> bool:
    host, to = env("SMTP_HOST"), env("ALERT_EMAIL_TO")
    if not (host and to):
        return False
    msg = EmailMessage()
    msg["Subject"], msg["From"], msg["To"] = subject, env("SMTP_FROM", env("SMTP_USER", "")), to
    msg.set_content(text)
    with smtplib.SMTP(host, int(env("SMTP_PORT", "587")), timeout=20) as s:
        s.starttls()
        if env("SMTP_USER"):
            s.login(env("SMTP_USER"), env("SMTP_PASSWORD", ""))
        s.send_message(msg)
    return True


def whatsapp(text: str) -> bool:
    """Meta WhatsApp Cloud API. Outside a 24h chat window Meta only delivers approved templates,
    so set WHATSAPP_TEMPLATE to a template with one body parameter; otherwise plain text is sent."""
    token, phone_id, to = env("WHATSAPP_TOKEN"), env("WHATSAPP_PHONE_ID"), env("WHATSAPP_TO")
    if not (token and phone_id and to):
        return False
    tpl = env("WHATSAPP_TEMPLATE")
    body = ({"type": "template", "template": {"name": tpl, "language": {"code": env("WHATSAPP_LANG", "en")},
                                               "components": [{"type": "body", "parameters": [
                                                   {"type": "text", "text": text[:1000]}]}]}}
            if tpl else {"type": "text", "text": {"body": text[:4000]}})
    r = requests.post(f"https://graph.facebook.com/v21.0/{phone_id}/messages", timeout=15,
                      headers={"Authorization": f"Bearer {token}"},
                      json={"messaging_product": "whatsapp", "to": to, **body})
    r.raise_for_status()
    return True


def push(a: Alert) -> list[str]:
    text = _text(a, env("DASHBOARD_URL"))
    sent = []
    for name, fn in (("telegram", lambda: telegram(text)),
                     ("email", lambda: email(f"Tradebuddy [{a.market}] {a.headline}", text)),
                     ("whatsapp", lambda: whatsapp(text))):
        try:
            if fn():
                sent.append(name)
        except Exception as e:  # noqa: BLE001
            log.warning("%s push failed: %s", name, e)
    return sent
