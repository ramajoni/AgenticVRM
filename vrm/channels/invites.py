"""Chat links and follow-ups across channels: one loan, one conversation, one link.

When a case is created (CRM lead or case API) the customer receives the welcome, the documents still needed and
their chat link: on their phone (Telegram, WhatsApp or SMS, whichever works first) and by email. The link is the
same every time and opens the same conversation in any browser, including the chat widget on the lender's site.

A web page cannot notify anyone, and a customer who has not opened their link has no chat at all. So reminders and
RM messages for them follow up on the same channels (FollowUp): a notice with the link on their phone (WhatsApp,
else SMS: approved templates, since free text is not allowed there) and the whole message by email. Telegram and
WhatsApp conversations need none of this: the dispatcher writes to them directly.
"""
from __future__ import annotations

import logging
import smtplib

log = logging.getLogger(__name__)
BUTTON = "Open your secure chat"
LINK_LABELS = {"telegram": "Telegram", "whatsapp": "WhatsApp", "sms": "SMS", "email": "email"}


def link_route(engine, case, available) -> list[str]:
    """Where the customer's chat link goes, best first: Telegram when they shared this number with the bot (the
    conversation starts right there), then WhatsApp, then SMS, then email. New cases and the calling agent use the
    same order, so the agent never promises a channel the system will not use."""
    phone = engine.phone_of(case)
    route = []
    if phone and engine.store.telegram_address_for(phone):
        route.append("telegram")
    if (case.whatsapp or phone) and ({"whatsapp", "wa"} & set(available)):
        route.append("whatsapp")
    if phone and "sms" in available:
        route.append("sms")
    if case.email:
        route.append("email")
    return route


class LinkMailer:
    def __init__(self, engine, email_channel, linker):
        self.engine, self.email, self.linker = engine, email_channel, linker  # linker(case) -> {"web": url, ...}

    async def invite(self, case) -> bool:
        """Email the welcome (with the documents still needed) and the chat link. False if not sent."""
        link = self.linker(case).get("web")
        if not (case.email and link) or case.opted_out_at:
            return False
        name = (case.full_name or case.display_name or "").split()
        text = self.engine.welcome(case, name[0] if name else None)
        return await self._send(case, self._subject(case), text, link, "chat link")

    async def relay(self, msg) -> bool:
        """A reminder or RM reply for a web chat customer: the page cannot push it, so it goes by email too."""
        if msg.kind not in ("nudge", "rm") or not msg.customer_id:
            return False
        case = self.engine.store.get_case(msg.customer_id)
        link = self.linker(case).get("web") if case else None
        if not (case and case.email and link) or case.opted_out_at:
            return False
        if msg.kind == "nudge":
            return await self._send(case, self._subject(case, "Reminder: "), msg.text, link, "reminder")
        return await self._send(case, self._subject(case, "New message: "), msg.text, link,
                                "relationship manager's message")

    def _subject(self, case, prefix: str = "") -> str:
        client = self.engine.config_for(case).client.name
        return f"{prefix}Your {client} loan application {case.application_no or case.urid}"

    async def _send(self, case, subject: str, text: str, link: str, what: str) -> bool:
        now = self.engine.clock()
        try:
            await self.email.send_link(case.email, subject, text, link, button=BUTTON)
        except Exception as e:  # the case goes on; the RM sees why the email did not go
            log.warning("emailing the %s for case %s failed: %s", what, case.urid, _reason(e))
            self.engine.store.log(case.customer_id, "system", "email",
                                  f"Could not email the {what} to {case.email}: {_reason(e)}", now)
            return False
        self.engine.store.log(case.customer_id, "system", "email", f"Emailed the {what} to {case.email}", now)
        return True


class FollowUp:
    """A reminder or RM message for a customer whose chat cannot notify them (the web chat or widget, or a link not
    opened yet): a notice with the chat link on their phone, WhatsApp else SMS, and the whole message by email."""

    def __init__(self, engine, linker, mailer: LinkMailer | None = None, whatsapp=None, sms=None):
        self.engine, self.linker, self.mailer = engine, linker, mailer
        self.phone = {name: ch for name, ch in (("whatsapp", whatsapp), ("sms", sms)) if ch}  # Karix, send-only

    def _phone_route(self, case) -> list[str]:
        return [c for c in link_route(self.engine, case, set(self.phone)) if c in self.phone]

    def channels(self, case) -> list[str]:
        """Where a follow-up for this customer goes: the phone channel tried first, then email."""
        return self._phone_route(case)[:1] + (["email"] if self.mailer and case.email else [])

    async def relay(self, msg) -> None:
        if msg.kind not in ("nudge", "rm") or not msg.customer_id:
            return
        case = self.engine.store.get_case(msg.customer_id)
        link = self.linker(case).get("web") if case else None
        if not (case and link) or case.opted_out_at:
            return
        for name in self._phone_route(case):
            phone = (case.whatsapp or self.engine.phone_of(case)) if name == "whatsapp" else self.engine.phone_of(case)
            try:
                result = await self.phone[name].send_notice(self.engine, case, phone, link)
            except Exception:
                log.exception("%s notice failed for %s", name, case.urid)
                result = {"sent": False, "detail": f"{LINK_LABELS[name]} did not accept the notice; see the server log."}
            self.engine.store.log(case.customer_id, "system", name, result["detail"], self.engine.clock())
            if result.get("sent"):
                break  # one phone notice is enough
        if self.mailer:
            await self.mailer.relay(msg)



def _reason(e: Exception) -> str:
    if isinstance(e, smtplib.SMTPResponseException):
        detail = e.smtp_error.decode(errors="replace") if isinstance(e.smtp_error, bytes) else str(e.smtp_error)
        return f"{e.smtp_code} {detail}"[:200]
    if isinstance(e, smtplib.SMTPRecipientsRefused):
        return "recipient refused"
    return type(e).__name__
