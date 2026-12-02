"""WhatsApp Business (Meta Cloud API) channel adapter.

Inbound:  Meta POSTs to /whatsapp/webhook. Signature is verified with the app secret,
          duplicates are dropped, and processing runs after the 200 is returned
          (Meta retries slow webhooks).
Outbound: text, interactive buttons or list (product choice), and approved templates
          when the 24-hour customer-service window has closed.

Env: WHATSAPP_TOKEN, WHATSAPP_PHONE_NUMBER_ID, WHATSAPP_VERIFY_TOKEN, WHATSAPP_APP_SECRET,
     WHATSAPP_API_VERSION (default v23.0)
"""
from __future__ import annotations

import hashlib
import hmac
import logging
import os
import re
from collections import OrderedDict
from datetime import datetime, timedelta

import httpx
from fastapi import APIRouter, BackgroundTasks, HTTPException, Request, Response

from vrm.channels.dispatch import Dispatcher
from vrm.core.config import WhatsAppConfig
from vrm.core.engine import Engine, Outbound

log = logging.getLogger(__name__)

SUPPORTED_MEDIA = {"application/pdf", "image/jpeg", "image/png", "image/webp"}
MAX_MEDIA_BYTES = 20 * 1024 * 1024
WINDOW = timedelta(hours=24)


class WhatsAppChannel:
    prefix = "wa"

    def __init__(self, engine: Engine, dispatcher: Dispatcher, cfg: WhatsAppConfig, *, token: str,
                 phone_number_id: str, verify_token: str, app_secret: str, api_version: str = "v23.0",
                 http: httpx.AsyncClient | None = None):
        if not app_secret:
            raise ValueError("WHATSAPP_APP_SECRET is required to verify webhook signatures")
        self.engine, self.dispatcher, self.cfg = engine, dispatcher, cfg
        self.token, self.phone_number_id = token, phone_number_id
        self.verify_token, self.app_secret = verify_token, app_secret.encode()
        self.base = f"https://graph.facebook.com/{api_version}"
        self.http = http or httpx.AsyncClient(timeout=30)
        self.seen: OrderedDict[str, None] = OrderedDict()   # recent message ids, for de-duplication
        self.last_inbound: dict[str, datetime] = {}         # wa_id -> last message time (24h window)
        self.router = APIRouter()
        self.router.add_api_route("/whatsapp/webhook", self.verify, methods=["GET"], summary="WhatsApp webhook verification")
        self.router.add_api_route("/whatsapp/webhook", self.receive, methods=["POST"], summary="WhatsApp messages and statuses")

    @classmethod
    def from_env(cls, engine: Engine, dispatcher: Dispatcher, cfg: WhatsAppConfig) -> "WhatsAppChannel | None":
        token = os.environ.get("WHATSAPP_TOKEN")
        if not token:
            return None
        return cls(engine, dispatcher, cfg, token=token,
                   phone_number_id=os.environ["WHATSAPP_PHONE_NUMBER_ID"],
                   verify_token=os.environ["WHATSAPP_VERIFY_TOKEN"],
                   app_secret=os.environ.get("WHATSAPP_APP_SECRET", ""),
                   api_version=os.environ.get("WHATSAPP_API_VERSION", "v23.0"))

    # ---------------------------------------------------------------- webhook
    async def verify(self, request: Request) -> Response:
        q = request.query_params
        if q.get("hub.mode") == "subscribe" and hmac.compare_digest(q.get("hub.verify_token", ""), self.verify_token):
            return Response(q.get("hub.challenge", ""), media_type="text/plain")
        raise HTTPException(403)

    async def receive(self, request: Request, background: BackgroundTasks) -> dict:
        body = await request.body()
        expected = "sha256=" + hmac.new(self.app_secret, body, hashlib.sha256).hexdigest()
        if not hmac.compare_digest(request.headers.get("x-hub-signature-256", ""), expected):
            raise HTTPException(401, "bad signature")
        payload = await request.json()
        for entry in payload.get("entry", []):
            for change in entry.get("changes", []):
                value = change.get("value", {})
                names = {c.get("wa_id"): c.get("profile", {}).get("name") for c in value.get("contacts", [])}
                for msg in value.get("messages", []):
                    if self._is_duplicate(msg.get("id", "")):
                        continue
                    background.add_task(self.handle, msg, names.get(msg.get("from")))
        return {"ok": True}

    def _is_duplicate(self, msg_id: str) -> bool:
        if msg_id in self.seen:
            return True
        self.seen[msg_id] = None
        if len(self.seen) > 5000:
            self.seen.popitem(last=False)
        return False

    async def handle(self, msg: dict, profile_name: str | None) -> None:
        wa_id = msg["from"]
        cid = f"wa:{wa_id}"
        self.last_inbound[wa_id] = self.engine.clock()
        kind = msg.get("type")
        try:
            if self.dispatcher.is_rm(cid) and kind == "text":
                await self._rm_command(wa_id, msg["text"]["body"])
                return
            if kind == "text":
                text = msg["text"]["body"].strip()
                if text.lower() in ("start", "restart", "/start") or not self.engine.store.get_case(cid):
                    out = await self.engine.on_start(cid, profile_name)
                else:
                    out = await self.engine.on_text(cid, text)
            elif kind == "interactive":
                inter = msg["interactive"]
                reply = inter.get("button_reply") or inter.get("list_reply") or {}
                out = await self.engine.on_choice(cid, reply.get("id", ""))
            elif kind == "button":  # quick-reply button on a template
                out = await self.engine.on_text(cid, msg["button"].get("text", ""))
            elif kind in ("image", "document"):
                media = msg[kind]
                mime = (media.get("mime_type") or "").split(";")[0]
                if mime not in SUPPORTED_MEDIA:
                    await self._send_text(wa_id, "Please send a photo or a PDF of the document.")
                    return
                await self._send_text(wa_id, "Got it, checking your document...")
                data = await self._download(media["id"])
                if data is None:
                    await self._send_text(wa_id, "That file is too large. Please send a file under 20 MB.")
                    return
                out = await self.engine.on_file(cid, data, mime, media.get("filename", ""))
            else:
                await self._send_text(wa_id, "I can read text, photos and PDFs. Please send your document "
                                             "as a photo or PDF.")
                return
            await self.dispatcher.deliver(out)
        except Exception:
            log.exception("failed to handle WhatsApp message from %s", wa_id)

    async def _rm_command(self, wa_id: str, text: str) -> None:
        t = text.strip()
        if t.lower() == "briefing":
            await self._send_text(wa_id, self.engine.briefing())
        elif t.lower().startswith("case "):
            rows = self.engine.store.timeline(t[5:].strip())
            lines = [f"{r['created_at'][11:16]} {r['direction']} {r['kind']}: {r['text']}" for r in rows[-20:]]
            await self._send_text(wa_id, "\n".join(lines) or "No such case.")
        else:
            await self._send_text(wa_id, "RM commands: 'briefing', or 'case <customer id>'.")

    # ---------------------------------------------------------------- outbound
    async def send(self, local_id: str, msg: Outbound, *, to_rm: bool) -> None:
        text = f"[Virtual RM] {msg.text}\n(case {msg.customer_id})" if to_rm else msg.text
        if not self._window_open(local_id):
            if to_rm:
                template = self.cfg.rm_alert_template
            elif msg.kind == "outreach":
                template = self.cfg.outreach_template
            else:
                template = self.cfg.reengage_template
            params = [_param(msg.text)] if to_rm else [_param(p) for p in msg.template_params]
            if template and params:
                await self._send_template(local_id, template, params)
            else:
                log.warning("24h window closed for %s and no template configured; message not sent", local_id)
            return
        if msg.options:
            await self._send_choices(local_id, text, msg.options)
        else:
            await self._send_text(local_id, text)

    def _window_open(self, wa_id: str) -> bool:
        now = self.engine.clock()
        last = self.last_inbound.get(wa_id)
        case = self.engine.store.get_case(f"wa:{wa_id}")
        # A case opened from the CRM has not heard from the customer yet; its timestamps say nothing.
        if case and case.customer_has_replied and (last is None or case.last_customer_at > last):
            last = case.last_customer_at
        return last is not None and now - last < WINDOW

    async def _send_text(self, to: str, text: str) -> None:
        for chunk in [text[i:i + 4000] for i in range(0, len(text), 4000)] or [""]:
            await self._post({"type": "text", "text": {"body": chunk, "preview_url": False}}, to)

    async def _send_choices(self, to: str, text: str, options: list[tuple[str, str]]) -> None:
        body = {"text": text[:1024]}
        if len(options) <= 3 and all(len(label) <= 20 for label, _ in options):
            action = {"buttons": [{"type": "reply", "reply": {"id": v, "title": l}} for l, v in options]}
            interactive = {"type": "button", "body": body, "action": action}
        else:
            rows = [{"id": v, "title": l[:24]} for l, v in options[:10]]
            interactive = {"type": "list", "body": body,
                           "action": {"button": "Choose", "sections": [{"title": "Options", "rows": rows}]}}
        await self._post({"type": "interactive", "interactive": interactive}, to)

    async def _send_template(self, to: str, name: str, params: list[str]) -> None:
        await self._post({"type": "template", "template": {
            "name": name, "language": {"code": self.cfg.template_language},
            "components": [{"type": "body", "parameters": [{"type": "text", "text": p} for p in params]}],
        }}, to)

    async def _post(self, message: dict, to: str) -> None:
        r = await self.http.post(f"{self.base}/{self.phone_number_id}/messages",
                                 headers={"Authorization": f"Bearer {self.token}"},
                                 json={"messaging_product": "whatsapp", "recipient_type": "individual",
                                       "to": to, **message})
        if r.status_code >= 400:
            log.error("WhatsApp send failed (%s): %s", r.status_code, r.text[:500])
            r.raise_for_status()

    async def _download(self, media_id: str) -> bytes | None:
        auth = {"Authorization": f"Bearer {self.token}"}
        meta = (await self.http.get(f"{self.base}/{media_id}", headers=auth)).raise_for_status().json()
        if int(meta.get("file_size") or 0) > MAX_MEDIA_BYTES:
            return None
        r = await self.http.get(meta["url"], headers=auth)
        r.raise_for_status()
        return r.content if len(r.content) <= MAX_MEDIA_BYTES else None


def _param(text: str) -> str:
    """Template parameters may not contain newlines, tabs or 4+ consecutive spaces."""
    return re.sub(r"\s+", " ", text).strip()[:1000]
