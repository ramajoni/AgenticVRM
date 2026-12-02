"""Email channel adapter: IMAP polling in, SMTP out, replies kept in one thread.

Each customer conversation stays in a single email thread (In-Reply-To / References).
Attachments (PDF, JPG, PNG) go through the same validation as any other channel.

Env: EMAIL_ADDRESS (the From address), EMAIL_SMTP_HOST, EMAIL_SMTP_PORT (587, STARTTLS),
     EMAIL_SMTP_USER / EMAIL_SMTP_PASSWORD (default: EMAIL_ADDRESS / EMAIL_PASSWORD),
     EMAIL_IMAP_HOST, EMAIL_IMAP_PORT (993), EMAIL_PASSWORD - the mailbox replies are read from.

Amazon SES: the SMTP user and password are the IAM SMTP credentials, EMAIL_ADDRESS must be a verified identity,
and SES has no mailbox. Without EMAIL_IMAP_HOST the channel is send-only (replies are not read).
"""
from __future__ import annotations

import asyncio
import email
import html
import email.policy
import imaplib
import logging
import os
import re
import smtplib
from dataclasses import dataclass, field
from email.message import EmailMessage
from email.utils import make_msgid, parseaddr

from vrm.channels.dispatch import Dispatcher
from vrm.core.config import EmailConfig
from vrm.core.engine import Engine, Outbound

log = logging.getLogger(__name__)

SUPPORTED_MEDIA = {"application/pdf", "image/jpeg", "image/png", "image/webp"}
MAX_ATTACHMENT_BYTES = 20 * 1024 * 1024


@dataclass
class Thread:
    subject: str
    last_message_id: str | None = None
    references: list[str] = field(default_factory=list)


@dataclass
class Inbound:
    sender: str
    display_name: str
    subject: str
    message_id: str | None
    references: list[str]
    text: str
    attachments: list[tuple[str, str, bytes]]  # (filename, mime, data)
    authenticated: bool
    automated: bool


class EmailChannel:
    prefix = "em"

    def __init__(self, engine: Engine, dispatcher: Dispatcher, cfg: EmailConfig, *, address: str, password: str,
                 imap_host: str | None, imap_port: int = 993, smtp_host: str, smtp_port: int = 587,
                 smtp_user: str | None = None, smtp_password: str | None = None):
        self.engine, self.dispatcher, self.cfg = engine, dispatcher, cfg
        self.address, self.password = address.lower(), password
        self.smtp_user, self.smtp_password = smtp_user or address, smtp_password or password
        self.imap_host, self.imap_port, self.smtp_host, self.smtp_port = imap_host, imap_port, smtp_host, smtp_port
        self.threads: dict[str, Thread] = {}
        self.default_subject = cfg.subject.format(client=engine.cfg.client.name)

    @classmethod
    def from_env(cls, engine: Engine, dispatcher: Dispatcher, cfg: EmailConfig) -> "EmailChannel | None":
        address = os.environ.get("EMAIL_ADDRESS")
        if not address:
            return None
        return cls(engine, dispatcher, cfg, address=address, password=os.environ.get("EMAIL_PASSWORD", ""),
                   imap_host=os.environ.get("EMAIL_IMAP_HOST") or None,
                   imap_port=int(os.environ.get("EMAIL_IMAP_PORT", 993)),
                   smtp_host=os.environ["EMAIL_SMTP_HOST"], smtp_port=int(os.environ.get("EMAIL_SMTP_PORT", 587)),
                   smtp_user=os.environ.get("EMAIL_SMTP_USER"), smtp_password=os.environ.get("EMAIL_SMTP_PASSWORD"))

    @property
    def reads_replies(self) -> bool:
        return bool(self.imap_host)

    # ---------------------------------------------------------------- inbound
    async def poll_forever(self) -> None:
        if not self.reads_replies:
            log.info("email is send-only: no EMAIL_IMAP_HOST, so replies are not read")
            return
        while True:
            try:
                for raw in await asyncio.to_thread(self._fetch_unseen):
                    await self.handle_raw(raw)
            except Exception:
                log.exception("email poll failed")
            await asyncio.sleep(self.cfg.poll_seconds)

    def _fetch_unseen(self) -> list[bytes]:
        with imaplib.IMAP4_SSL(self.imap_host, self.imap_port) as imap:
            imap.login(self.address, self.password)
            imap.select("INBOX")
            _, data = imap.search(None, "UNSEEN")
            out = []
            for num in data[0].split():
                _, parts = imap.fetch(num, "(RFC822)")  # marks the message \\Seen
                out += [p[1] for p in parts if isinstance(p, tuple)]
            return out

    async def handle_raw(self, raw: bytes) -> None:
        msg = parse(raw)
        if msg.sender == self.address or msg.automated:
            return  # never answer ourselves, auto-replies or bulk mail - avoids mail loops
        if self.cfg.require_sender_auth and not msg.authenticated:
            log.warning("ignoring unauthenticated email from %s", msg.sender)
            return
        thread = self.threads.setdefault(msg.sender, Thread(subject=msg.subject or self.default_subject))
        thread.last_message_id = msg.message_id
        thread.references = (msg.references + ([msg.message_id] if msg.message_id else []))[-20:]
        cid = f"em:{msg.sender}"
        try:
            if self.dispatcher.is_rm(cid):
                await self._rm_command(msg)
                return
            out: list[Outbound] = []
            if not self.engine.store.get_case(cid) or msg.text.strip().lower() in ("start", "restart"):
                out += await self.engine.on_start(cid, msg.display_name or None)
            elif msg.text.strip():
                out += await self.engine.on_text(cid, msg.text)
            for filename, mime, data in msg.attachments:
                out += await self.engine.on_file(cid, data, mime, filename)
            await self.dispatcher.deliver(_merge(out, cid))
        except Exception:
            log.exception("failed to handle email from %s", msg.sender)

    async def _rm_command(self, msg: Inbound) -> None:
        words = (msg.subject + " " + msg.text).lower()
        reply = self.engine.briefing() if "briefing" in words else "RM commands: send 'briefing' in the subject."
        await self.send(msg.sender, Outbound("rm", reply), to_rm=False)

    # ---------------------------------------------------------------- outbound
    async def send(self, local_id: str, msg: Outbound, *, to_rm: bool) -> None:
        body = msg.text
        if msg.options:
            body += "\n\nReply with the number:\n" + "\n".join(f"{i}. {label}" for i, (label, _) in
                                                             enumerate(msg.options, 1))
        if to_rm:
            body = f"{msg.text}\n\nCase: {msg.customer_id}"
        thread = self.threads.get(local_id)
        first_contact = thread is None and msg.kind == "outreach"  # we write first: no "Re:"
        thread = thread or Thread(subject=self.default_subject)
        em = EmailMessage()
        em["From"] = f"{self.engine.cfg.client.name} Virtual RM <{self.address}>"
        em["To"] = local_id
        subject = "Virtual RM alert" if to_rm else thread.subject
        keep = to_rm or first_contact or subject.lower().startswith("re:")
        em["Subject"] = subject if keep else f"Re: {subject}"
        em["Message-ID"] = make_msgid(domain=self.address.split("@")[-1])
        em["Auto-Submitted"] = "auto-replied"
        if thread.last_message_id and not to_rm:
            em["In-Reply-To"] = thread.last_message_id
            em["References"] = " ".join(thread.references)
        em.set_content(body + "\n\n-- \nYou can reply to this email with photos or PDFs of your documents.")
        await asyncio.to_thread(self._smtp_send, em)

    async def send_link(self, to: str, subject: str, text: str, link: str, *, button: str = "Open") -> None:
        """A standalone email carrying a link (the customer's chat link): plain text plus an HTML button."""
        em = EmailMessage()
        em["From"] = f"{self.engine.cfg.client.name} Virtual RM <{self.address}>"
        em["To"] = to
        em["Subject"] = subject
        em["Message-ID"] = make_msgid(domain=self.address.split("@")[-1])
        em["Auto-Submitted"] = "auto-generated"
        footer = "This link is for your application only; please do not forward it."
        if not self.reads_replies:
            footer += " Replies to this email are not read - please use the chat."
        em.set_content(f"{text}\n\n{button}: {link}\n\n-- \n{footer}")
        paras = "".join(f'<p style="margin:0 0 14px">{html.escape(p).replace(chr(10), "<br>")}</p>'
                        for p in text.split("\n\n"))
        href = html.escape(link, quote=True)
        em.add_alternative(
            '<!doctype html><html><body style="margin:0;padding:24px;background:#f5f7f7;'
            'font-family:Segoe UI,Arial,sans-serif;color:#1f2933;font-size:15px;line-height:1.5">'
            '<div style="max-width:560px;margin:0 auto;background:#ffffff;border-radius:12px;padding:28px">'
            f'{paras}<p style="margin:22px 0"><a href="{href}" style="background:#0f766e;color:#ffffff;'
            f'text-decoration:none;padding:12px 22px;border-radius:999px;font-weight:600;display:inline-block">'
            f'{html.escape(button)}</a></p><p style="margin:0;color:#6b7280;font-size:12px">'
            f'{html.escape(footer)}<br>If the button does not work, open: {href}</p></div></body></html>',
            subtype="html")
        await asyncio.to_thread(self._smtp_send, em)

    def _smtp_send(self, em: EmailMessage) -> None:
        with smtplib.SMTP(self.smtp_host, self.smtp_port, timeout=30) as smtp:
            smtp.starttls()
            smtp.login(self.smtp_user, self.smtp_password)
            smtp.send_message(em)


def _merge(messages: list[Outbound], cid: str) -> list[Outbound]:
    """Combine several customer replies from one inbound email into a single outbound email."""
    mine = [m for m in messages if m.to == "customer" and m.customer_id == cid]
    if len(mine) <= 1:
        return messages
    merged = Outbound("customer", "\n\n".join(m.text for m in mine), cid,
                      options=next((m.options for m in reversed(mine) if m.options), []))
    return [merged] + [m for m in messages if m not in mine]


def parse(raw: bytes) -> Inbound:
    msg = email.message_from_bytes(raw, policy=email.policy.default)
    name, sender = parseaddr(str(msg.get("From", "")))
    auth = " ".join(str(h) for h in msg.get_all("Authentication-Results", [])).lower()
    automated = (str(msg.get("Auto-Submitted", "no")).lower() != "no"
                 or str(msg.get("Precedence", "")).lower() in ("bulk", "junk", "list", "auto_reply")
                 or bool(msg.get("List-Id")))
    body = msg.get_body(preferencelist=("plain", "html"))
    text = ""
    if body is not None:
        text = body.get_content()
        if body.get_content_type() == "text/html":
            text = re.sub(r"<[^>]+>", " ", re.sub(r"(?is)<(script|style).*?</\1>", "", text))
    attachments = []
    for part in msg.iter_attachments():
        mime = part.get_content_type()
        if mime in SUPPORTED_MEDIA:
            data = part.get_payload(decode=True) or b""
            if 0 < len(data) <= MAX_ATTACHMENT_BYTES:
                attachments.append((part.get_filename() or "attachment", mime, data))
    return Inbound(
        sender=sender.lower(), display_name=name, subject=str(msg.get("Subject", "")),
        message_id=msg.get("Message-ID"), references=str(msg.get("References", "")).split(),
        text=strip_quoted(text), attachments=attachments,
        authenticated=("dkim=pass" in auth or "spf=pass" in auth), automated=automated,
    )


def strip_quoted(text: str) -> str:
    """Keep only the new part of a reply: drop quoted history and signatures."""
    lines = []
    for line in text.splitlines():
        s = line.strip()
        if s.startswith(">") or re.match(r"^On .+wrote:$", s) or s in ("-- ", "--") \
                or s.startswith("-----Original Message-----") or re.match(r"^From: .+", s) and lines:
            break
        lines.append(line)
    return "\n".join(lines).strip()
