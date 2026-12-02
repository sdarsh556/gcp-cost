from __future__ import annotations

import logging
import os
import smtplib
import ssl
from email.message import EmailMessage
from email.utils import formatdate, make_msgid
from pathlib import Path

from ..config import EmailConfig

log = logging.getLogger(__name__)

XLSX_TYPE = ("application", "vnd.openxmlformats-officedocument.spreadsheetml.sheet")


def build_message(
    config: EmailConfig,
    subject: str,
    html_body: str,
    text_body: str,
    to: list[str],
    cc: list[str] | None = None,
    attachments: list[Path] | None = None,
) -> EmailMessage:
    message = EmailMessage()
    message["Subject"] = subject
    message["From"] = config.sender
    message["To"] = ", ".join(to)
    if cc:
        message["Cc"] = ", ".join(cc)
    message["Date"] = formatdate(localtime=True)
    domain = config.sender.split("@")[-1] if "@" in config.sender else None
    message["Message-ID"] = make_msgid(domain=domain)
    message.set_content(text_body)
    message.add_alternative(html_body, subtype="html")
    for path in attachments or []:
        message.add_attachment(path.read_bytes(), maintype=XLSX_TYPE[0], subtype=XLSX_TYPE[1], filename=path.name)
    return message


def _context(config: EmailConfig) -> ssl.SSLContext:
    context = ssl.create_default_context(cafile=config.ca_file or None)
    if not config.verify_tls:
        context.check_hostname = False
        context.verify_mode = ssl.CERT_NONE
    return context


def send_message(config: EmailConfig, message: EmailMessage, recipients: list[str]) -> None:
    password = config.password or os.environ.get("SMTP_PASSWORD", "")
    timeout = config.timeout_seconds
    if config.security == "ssl":
        server = smtplib.SMTP_SSL(config.smtp_host, config.smtp_port, context=_context(config), timeout=timeout)
    else:
        server = smtplib.SMTP(config.smtp_host, config.smtp_port, timeout=timeout)
    with server:
        server.ehlo()
        if config.security == "starttls":
            server.starttls(context=_context(config))
            server.ehlo()
        if config.login:
            server.login(config.username, password)
        server.send_message(message, from_addr=config.sender, to_addrs=recipients)
    log.info("Email '%s' sent to %d recipient(s) via %s:%s", message["Subject"], len(recipients), config.smtp_host, config.smtp_port)
