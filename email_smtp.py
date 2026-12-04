"""SMTP delivery for Forest Fair email sign-in codes."""

from __future__ import annotations

import html
import os
import smtplib
import ssl
from email.message import EmailMessage
from email.utils import formataddr

from auth_email import EmailCodeService


def send_email_code(recipient: str, code: str) -> None:
    """Send an OTP using SMTP settings from the process environment."""
    recipient = EmailCodeService.normalize_email(recipient)
    host = os.environ.get("SMTP_HOST", "").strip()
    username = os.environ.get("SMTP_USERNAME", "").strip()
    password = os.environ.get("SMTP_PASSWORD", "")
    sender = os.environ.get("SMTP_FROM_EMAIL", username).strip()
    security = os.environ.get("SMTP_SECURITY", "starttls").strip().lower()

    try:
        port = int(os.environ.get("SMTP_PORT", "587"))
    except ValueError as exc:
        raise ValueError("SMTP_PORT must be an integer") from exc

    if not host or not username or not password or not sender:
        raise RuntimeError("SMTP is not fully configured")
    if security not in {"starttls", "ssl"}:
        raise ValueError("SMTP_SECURITY must be starttls or ssl")
    if not 1 <= port <= 65535:
        raise ValueError("SMTP_PORT is outside the valid range")

    message = EmailMessage()
    message["Subject"] = "Код входа в Forest Fair"
    message["From"] = formataddr(("Forest Fair", sender))
    message["To"] = recipient
    message.set_content(
        "Здравствуйте!\n\n"
        f"Ваш код для входа в Forest Fair: {code}\n\n"
        "Код действует 10 минут. Если вы не запрашивали вход, просто "
        "проигнорируйте это письмо."
    )
    safe_code = html.escape(code)
    message.add_alternative(
        "<!doctype html><html lang=\"ru\"><body style=\"margin:0;background:#f1f5f2;"
        "font-family:Arial,sans-serif;color:#1c2a22;padding:28px 12px\">"
        "<div style=\"max-width:480px;margin:auto;background:#fff;border-radius:16px;"
        "padding:32px;box-shadow:0 8px 28px #173a2718\">"
        "<div style=\"font-size:13px;letter-spacing:2px;color:#52735d\">FOREST FAIR</div>"
        "<h1 style=\"font-size:24px;margin:12px 0\">Вход в аккаунт</h1>"
        "<p style=\"line-height:1.55\">Введите этот одноразовый код на сайте Forest Fair:</p>"
        f"<div style=\"margin:24px 0;padding:18px;text-align:center;background:#edf5ee;"
        "border-radius:12px\">"
        f"<span style=\"font-size:34px;font-weight:700;letter-spacing:8px;color:#234b32\">{safe_code}</span>"
        "</div><p style=\"color:#59675e;line-height:1.55\">Код действует 10 минут. "
        "Если вы не запрашивали вход, проигнорируйте письмо.</p>"
        "<p style=\"font-size:12px;color:#839087;margin-top:28px\">Forest Fair — Лесная Ярмарка</p>"
        "</div></body></html>",
        subtype="html",
    )

    context = ssl.create_default_context()
    if security == "ssl":
        with smtplib.SMTP_SSL(host, port, timeout=20, context=context) as smtp:
            smtp.login(username, password)
            smtp.send_message(message)
    else:
        with smtplib.SMTP(host, port, timeout=20) as smtp:
            smtp.ehlo()
            smtp.starttls(context=context)
            smtp.ehlo()
            smtp.login(username, password)
            smtp.send_message(message)
