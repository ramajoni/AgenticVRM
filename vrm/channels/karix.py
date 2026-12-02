"""Karix (Tanla) WhatsApp and SMS: the customer's chat link and reminders, sent to their phone.

Both are send-only here: the conversation itself happens in the chat the link opens (web chat, Telegram). That is
what the calling agent promises ("a secure upload link arrives on WhatsApp") and what the CRM flow needs.

SMS: Karix's JSON API (documented in Karix's partner integration guides):
  POST {KARIX_SMS_URL}   default https://japi.instaalerts.zone/httpapi/JsonReceiver
  {"ver": "1.0", "key": KARIX_SMS_KEY, "messages": [{"dest": ["91XXXXXXXXXX"], "text": ..., "send": KARIX_SMS_SENDER}]}
  -> {"status": {"code": "200", "desc": "Request Accepted"}, "ackid": "..."}; failures carry negative codes.
  India's DLT rules: the text must match a template registered on DLT (and whitelisted with Karix) exactly, so the
  wording is configured (channels.sms.link_text), not written by the AI. Some accounts also need an Authorization
  header (KARIX_SMS_AUTH) and a pod-specific URL.

WhatsApp: Karix's messaging API for WhatsApp Business (WABA). Karix publishes this only to account holders, so the
request below follows its commonly used shape and is isolated in KarixWhatsApp.payload() - confirm it against the
documentation in your Karix account. Business-initiated WhatsApp messages must be pre-approved templates
(channels.karix_whatsapp.link_template, with its parameters in order).
"""
from __future__ import annotations

import logging
import os

import httpx

from vrm.core.config import ChannelsConfig

log = logging.getLogger(__name__)
SMS_URL = "https://japi.instaalerts.zone/httpapi/JsonReceiver"
WA_URL = "https://rcmapi.instaalerts.zone/services/rcm/sendMessage"
SMS_ERRORS = {"-103": "this server's IP address is not whitelisted with Karix", "-104": "the Karix account has expired",
              "-105": "the Karix account is inactive", "-106": "the Karix key was rejected",
              "-112": "the phone number was rejected", "-123": "TRAI quiet hours (no promotional SMS now)"}


def link_values(engine, case, link: str) -> dict:
    name = (case.full_name or case.display_name or "").split()
    return {"name": name[0] if name else "Customer", "loan_no": case.application_no or case.urid or "",
            "link": link, "client": engine.config_for(case).client.name, "ref": case.urid or ""}


class KarixSMS:
    label = "SMS"

    def __init__(self, cfg: ChannelsConfig, *, key: str, sender: str, url: str = SMS_URL, auth: str | None = None,
                 http: httpx.AsyncClient | None = None):
        self.cfg, self.key, self.sender, self.url, self.auth = cfg, key, sender, url, auth
        self.http = http or httpx.AsyncClient(timeout=20)

    @classmethod
    def from_env(cls, cfg: ChannelsConfig) -> "KarixSMS | None":
        key, sender = os.environ.get("KARIX_SMS_KEY"), os.environ.get("KARIX_SMS_SENDER")
        if not (key and sender):
            return None
        return cls(cfg, key=key, sender=sender, url=os.environ.get("KARIX_SMS_URL") or SMS_URL,
                   auth=os.environ.get("KARIX_SMS_AUTH") or None)

    def payload(self, phone: str, text: str) -> dict:
        message = {"dest": [phone], "text": text, "send": self.sender}
        if self.cfg.sms.type:
            message["type"] = self.cfg.sms.type
        return {"ver": "1.0", "key": self.key, "messages": [message]}

    async def send_link(self, engine, case, phone: str, link: str) -> dict:
        return await self._send(case, phone, self.cfg.sms.link_text.format_map(link_values(engine, case, link)),
                                "Chat link")

    async def send_notice(self, engine, case, phone: str, link: str) -> dict:
        """A reminder or RM message for a web chat customer: the registered notice (else the link text) with the link."""
        text = (self.cfg.sms.notice_text or self.cfg.sms.link_text).format_map(link_values(engine, case, link))
        return await self._send(case, phone, text, "Message notice")

    async def _send(self, case, phone: str, text: str, what: str) -> dict:
        headers = {"Content-Type": "application/json"} | ({"Authorization": self.auth} if self.auth else {})
        try:
            r = await self.http.post(self.url, json=self.payload(phone, text), headers=headers)
            data = r.json() if r.content else {}
        except (httpx.HTTPError, ValueError) as e:
            log.warning("Karix SMS failed for %s: %s", case.urid, e)
            return {"sent": False, "detail": f"Karix SMS could not be reached ({type(e).__name__})."}
        code = str((data.get("status") or {}).get("code", r.status_code))
        if r.status_code == 200 and code == "200":
            return {"sent": True, "detail": f"{what} sent by SMS to +{phone}.", "id": data.get("ackid")}
        desc = SMS_ERRORS.get(code) or (data.get("status") or {}).get("desc") or f"HTTP {r.status_code}"
        return {"sent": False, "detail": f"Karix refused the SMS: {desc} (code {code})."}


class KarixWhatsApp:
    label = "WhatsApp"

    def __init__(self, cfg: ChannelsConfig, *, token: str, sender: str, url: str = WA_URL, webhook_id: str | None = None,
                 http: httpx.AsyncClient | None = None):
        self.cfg, self.token, self.sender, self.url, self.webhook_id = cfg, token, sender, url, webhook_id
        self.http = http or httpx.AsyncClient(timeout=20)

    @classmethod
    def from_env(cls, cfg: ChannelsConfig) -> "KarixWhatsApp | None":
        token, sender = os.environ.get("KARIX_WA_TOKEN"), os.environ.get("KARIX_WA_SENDER")
        if not (token and sender and cfg.karix_whatsapp.link_template):
            return None
        return cls(cfg, token=token, sender=sender.lstrip("+"), url=os.environ.get("KARIX_WA_URL") or WA_URL,
                   webhook_id=os.environ.get("KARIX_WA_WEBHOOK_ID") or None)

    def payload(self, phone: str, template: str, params: list[str], reference: str) -> dict:
        """The Karix WABA send request. Confirm field names against your Karix account's API documentation."""
        message = {
            "channel": "WABA",
            "content": {"preview_url": False, "type": "TEMPLATE",
                        "template": {"templateId": template,
                                     "parameterValues": {str(i): v for i, v in enumerate(params)}}},
            "recipient": {"to": phone, "recipient_type": "individual",
                          "reference": {"cust_ref": reference, "messageTag1": "vrm-chat-link"}},
            "sender": {"from": self.sender},
        }
        if self.webhook_id:
            message["preferences"] = {"webHookDNId": self.webhook_id}
        return {"message": message, "metaData": {"version": "v1.0.9"}}

    async def send_link(self, engine, case, phone: str, link: str) -> dict:
        return await self._send(engine, case, phone, link, self.cfg.karix_whatsapp.link_template, "Chat link")

    async def send_notice(self, engine, case, phone: str, link: str) -> dict:
        """A reminder or RM message for a web chat customer: the approved notice template (else the link template)."""
        wa = self.cfg.karix_whatsapp
        return await self._send(engine, case, phone, link, wa.notice_template or wa.link_template, "Message notice")

    async def _send(self, engine, case, phone: str, link: str, template: str, what: str) -> dict:
        values = link_values(engine, case, link)
        params = [str(values.get(p, "")) for p in self.cfg.karix_whatsapp.link_parameters]
        try:
            r = await self.http.post(self.url, json=self.payload(phone, template, params, case.urid or ""),
                                     headers={"Authentication": f"Bearer {self.token}",
                                              "Content-Type": "application/json"})
            data = r.json() if r.content else {}
        except (httpx.HTTPError, ValueError) as e:
            log.warning("Karix WhatsApp failed for %s: %s", case.urid, e)
            return {"sent": False, "detail": f"Karix WhatsApp could not be reached ({type(e).__name__})."}
        code = str(data.get("statusCode") or data.get("code") or r.status_code)
        if r.status_code in (200, 202) and code in ("200", "202"):
            return {"sent": True, "detail": f"{what} sent on WhatsApp to +{phone}.", "id": data.get("mid")}
        desc = data.get("statusDesc") or data.get("message") or f"HTTP {r.status_code}"
        return {"sent": False, "detail": f"Karix refused the WhatsApp message: {desc} (code {code})."}
