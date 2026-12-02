"""Outbound voice calls through Sarvam Voice Agents (formerly Samvaad).

A new CRM lead with a phone number gets a call from your Sarvam agent, in the languages the agent is
built for. The written follow-up (WhatsApp or email) goes out when the call result arrives.

  POST https://apps.sarvam.ai/api/outbounds/v1/orgs/{org}/workspaces/{workspace}/outbounds  (X-API-Key)
    -> {"attempt_id": ...}
  After the attempt Sarvam POSTs the result (status, duration, transcript, final agent variables) to
  webhook_config.url, which must be public: <PUBLIC_BASE_URL>/voice/sarvam/webhook.

Sarvam documents no signature on that webhook. So each call carries an HMAC of the case id in
webhook_config.metadata (which Sarvam echoes back), and the attempt_id must match the call we placed.
"""
from __future__ import annotations

import hashlib
import hmac
import ipaddress
import logging
import os
from datetime import timedelta
from urllib.parse import quote, urlparse

import httpx
from fastapi import APIRouter, HTTPException, Request

from vrm.channels.dispatch import Dispatcher
from vrm.core.config import VoiceConfig
from vrm.core.engine import Engine

log = logging.getLogger(__name__)

API = "https://apps.sarvam.ai/api/outbounds/v1"
ANALYTICS = "https://apps.sarvam.ai/api/analytics/v1"
FINAL = {"no_answer": "no_answer", "not_answered": "no_answer", "busy": "busy", "failed": "failed"}
WEBHOOK_PATH = "/voice/sarvam/webhook"
ENV = ["SARVAM_API_KEY", "SARVAM_ORG_ID", "SARVAM_WORKSPACE_ID", "SARVAM_APP_ID", "SARVAM_APP_VERSION",
       "SARVAM_CONNECTION_ID", "SARVAM_AGENT_PHONE", "SARVAM_WEBHOOK_SECRET", "PUBLIC_BASE_URL"]


def _is_private_ip(host: str) -> bool:
    try:
        return ipaddress.ip_address(host).is_private
    except ValueError:
        return False


def follow_up_channel(engine: Engine, case, channels=()) -> str:
    """Where the upload link will really go after a call, so the agent never promises a channel we cannot use."""
    from vrm.channels.invites import LINK_LABELS, link_route
    route = link_route(engine, case, channels)
    return LINK_LABELS[route[0]] if route else ""


def case_facts(engine: Engine, customer_id: str, phone: str | None = None, channels=()) -> dict[str, str]:
    """What a calling agent knows about the case (Sarvam and OpenAI calls alike)."""
    case = engine.store.get_case(customer_id)
    product = engine.product(case)
    name = case.full_name or case.display_name or ""
    received, pending = engine.document_summary(customer_id)
    if not product:
        status = "Product not chosen yet."
    elif not received:
        status = "No documents received yet."
    else:
        status = f"Received: {', '.join(received)}." + (f" Still needed: {', '.join(pending)}." if pending else "")
    phone = phone or engine.phone_of(case)
    values = {
        "customer_name": name, "first_name": name.split()[0] if name.split() else "",
        "phone": f"+{phone}" if phone else "", "product": product.name if product else "",
        "documents_needed": ", ".join(pending), "document_status": status,
        "client_name": engine.cfg.client.name, "rm_name": engine.cfg.client.rm_name, "case_id": customer_id,
        "follow_up_channel": follow_up_channel(engine, case, channels),
        "application_no": case.application_no or "",
    }
    return values


def build_agent_variables(engine: Engine, cfg: VoiceConfig, customer_id: str,
                          phone: str | None = None, channels=()) -> dict[str, str]:
    """The case facts the agent starts the conversation with, under the agent's own variable names."""
    values = case_facts(engine, customer_id, phone, channels)
    return {var: values.get(source, "") for var, source in cfg.agent_variables.items()}


async def follow_up_after_call(engine: Engine, dispatcher: Dispatcher, follow_up, customer_id: str, status: str) -> None:
    """The agent tells the customer an upload link follows. A case that is not open in a chat yet gets it on the
    channels we can reach (follow_up, e.g. Telegram and email); with none, the RM is asked to send it."""
    case = engine.store.get_case(customer_id)
    if status != "connected" or not case or case.bound or case.opted_out_at or case.stage in ("closed", "delivered"):
        return
    result = await follow_up(case) if follow_up else {}
    if not any((r or {}).get("sent") for r in (result or {}).values()):
        await dispatcher.deliver(engine._escalate(
            case.customer_id, "The upload link was promised on the call, but there is no WhatsApp, Telegram or "
            "email to send it to: please share the customer's chat link with them.", engine.clock()))


class SarvamVoice:
    label = "Sarvam voice agent"

    def __init__(self, engine: Engine, dispatcher: Dispatcher, cfg: VoiceConfig, *, api_key: str, org_id: str,
                 workspace_id: str, app_id: str, app_version: int, connection_id: str, agent_phone_number: str,
                 public_base_url: str, secret: str, http: httpx.AsyncClient | None = None):
        self.engine, self.dispatcher, self.cfg = engine, dispatcher, cfg
        self.follow_up = None  # async follow_up(case) -> {"telegram": {"sent": bool}, "email": {...}} (server's announce)
        self.link_channels: set[str] = set()  # link-only channels the server has, e.g. {"whatsapp", "sms"} (Karix)
        self.api_key, self.app_id, self.app_version = api_key, app_id, app_version
        self.connection_id, self.agent_phone_number = connection_id, agent_phone_number
        self.url = f"{API}/orgs/{org_id}/workspaces/{workspace_id}/outbounds"
        self.analytics = f"{ANALYTICS}/{org_id}/{workspace_id}/{app_id}"
        self.webhook_url = public_base_url.rstrip("/") + WEBHOOK_PATH
        self.secret = secret.encode()
        self.http = http or httpx.AsyncClient(timeout=30)
        self.router = APIRouter()
        self.router.add_api_route(WEBHOOK_PATH, self.receive, methods=["POST"], summary="Sarvam call results")

    @classmethod
    def from_env(cls, engine: Engine, dispatcher: Dispatcher, cfg: VoiceConfig) -> "SarvamVoice | None":
        env = {name: os.environ.get(name, "").strip() for name in ENV}
        if not env["SARVAM_API_KEY"]:
            return None
        missing = [name for name, value in env.items() if not value]
        if missing:
            log.warning("Sarvam voice calls are off until these are set: %s", ", ".join(missing))
            return None
        host = urlparse(env["PUBLIC_BASE_URL"]).hostname or ""
        if host == "localhost" or _is_private_ip(host):
            log.warning("PUBLIC_BASE_URL (%s) is not reachable from the internet: Sarvam will place calls but "
                        "their results will not arrive. Use a public URL, e.g. an ngrok tunnel.", host)
        return cls(engine, dispatcher, cfg, api_key=env["SARVAM_API_KEY"], org_id=env["SARVAM_ORG_ID"],
                   workspace_id=env["SARVAM_WORKSPACE_ID"], app_id=env["SARVAM_APP_ID"],
                   app_version=int(env["SARVAM_APP_VERSION"]), connection_id=env["SARVAM_CONNECTION_ID"],
                   agent_phone_number=env["SARVAM_AGENT_PHONE"], public_base_url=env["PUBLIC_BASE_URL"],
                   secret=env["SARVAM_WEBHOOK_SECRET"])

    def token(self, customer_id: str) -> str:
        return hmac.new(self.secret, customer_id.encode(), hashlib.sha256).hexdigest()

    def can_call_now(self) -> bool:
        start, end = self.cfg.allowed_hours
        return start <= self.engine.clock().hour < end

    def agent_variables(self, customer_id: str, phone: str | None = None) -> dict[str, str]:
        return build_agent_variables(self.engine, self.cfg, customer_id, phone,
                                     set(self.dispatcher.channels) | self.link_channels)

    async def _follow_up(self, customer_id: str, status: str) -> None:
        await follow_up_after_call(self.engine, self.dispatcher, self.follow_up, customer_id, status)

    async def call(self, customer_id: str, phone: str) -> str | None:
        """Place the call. phone: digits with country code. Returns Sarvam's attempt_id, or None if it failed."""
        app_config = {
            "app_id": self.app_id, "app_version": self.app_version,
            "connection_config": {"connection_id": self.connection_id, "agent_phone_number": self.agent_phone_number},
            "agent_variables": self.agent_variables(customer_id, phone),
        }
        if self.cfg.initial_language:
            app_config["app_overrides"] = {"initial_language_name": self.cfg.initial_language}
        body = {"app_config": app_config, "user_config": {"user_phone_number": f"+{phone}"},
                "webhook_config": {"url": self.webhook_url,
                                   "metadata": {"customer_id": customer_id, "token": self.token(customer_id)}}}
        now = self.engine.clock()
        try:
            r = await self.http.post(self.url, headers={"X-API-Key": self.api_key}, json=body)
            attempt = r.json().get("attempt_id") if r.status_code < 400 else None
        except (httpx.HTTPError, ValueError) as e:
            r, attempt = None, None
            log.error("Sarvam call request failed: %s", e)
        if not attempt:
            if r is not None:
                log.error("Sarvam call refused (%s): %s", r.status_code, r.text[:500])
            self.engine.store.log(customer_id, "system", "call", "Voice call could not be placed; writing instead", now)
            return None
        self.engine.store.update_case(customer_id, voice_attempt_id=attempt)
        self.engine.store.log(customer_id, "system", "call", f"Voice call placed (attempt {attempt})", now)
        return attempt

    async def reconcile(self) -> int:
        """Results for calls still waiting, read from Sarvam's analytics: the fallback when the result webhook
        cannot reach this server (no public URL) or was lost. Unanswered calls can take ~20 minutes to appear.
        Returns how many results were applied."""
        pending = [c for c in self.engine.store.all_cases() if c.voice_attempt_id]
        if not pending:
            return 0
        now = self.engine.clock()
        params = {"start_datetime": (now - timedelta(hours=6)).isoformat(timespec="seconds"),
                  "end_datetime": (now + timedelta(minutes=5)).isoformat(timespec="seconds"), "limit": 200}
        try:
            r = await self.http.get(f"{self.analytics}/attempts", params=params, headers={"X-API-Key": self.api_key})
            items = {x.get("attempt_id"): x for x in r.json().get("items", [])} if r.status_code == 200 else {}
        except (httpx.HTTPError, ValueError) as e:
            log.warning("Sarvam analytics unavailable: %s", e)
            return 0
        applied = 0
        for case in pending:
            x = items.get(case.voice_attempt_id)
            if not x:
                continue
            status = str(x.get("connectivity_status") or "").lower()
            failure = x.get("failure_reason")
            failure = None if failure in (None, "NO_FAILURE_REASON") else failure
            if not (x.get("end_datetime") or status in FINAL or failure):
                continue  # still ringing or in progress
            transcript = []
            if status == "connected" and x.get("interaction_id"):
                try:
                    t = await self.http.get(f"{self.analytics}/transcripts/" + quote(x["interaction_id"], safe=""),
                                            headers={"X-API-Key": self.api_key})
                    transcript = [("agent" if m.get("role") == "assistant" else "user", m.get("content") or "")
                                  for m in t.json().get("messages", []) if m.get("content")]
                except (httpx.HTTPError, ValueError) as e:
                    log.warning("Sarvam transcript unavailable for %s: %s", case.voice_attempt_id, e)
            out = self.engine.record_call(
                case.customer_id, status="connected" if status == "connected" else FINAL.get(status, "failed"),
                duration=x.get("duration_in_seconds"), transcript=transcript,
                variables=x.get("agent_variables") or {}, failure_reason=failure,
                sent=self.agent_variables(case.customer_id), summary_key=self.cfg.summary_variable)
            await self.dispatcher.deliver(out)
            await self._follow_up(case.customer_id, "connected" if status == "connected" else "failed")
            applied += 1
        return applied

    async def receive(self, request: Request) -> dict:
        try:
            data = await request.json()
        except ValueError:
            raise HTTPException(400, "invalid JSON")
        meta = ((data.get("webhook_config") or {}).get("metadata") or {}) if isinstance(data, dict) else {}
        customer_id = str(meta.get("customer_id") or "")
        if not customer_id or not hmac.compare_digest(str(meta.get("token") or ""), self.token(customer_id)):
            raise HTTPException(401, "invalid token")
        case = self.engine.store.get_case(customer_id)
        if not case or not case.voice_attempt_id or data.get("attempt_id") != case.voice_attempt_id:
            return {"ok": True, "ignored": "not the call we are waiting for"}  # duplicate or stale: no retry
        transcript = [(t.get("role", ""), t["en_text"]) for t in data.get("interaction_transcript") or []
                      if isinstance(t, dict) and t.get("en_text")]
        out = self.engine.record_call(
            customer_id, status=data.get("status") or "failed", duration=data.get("duration"),
            transcript=transcript, variables=data.get("final_agent_variables") or {},
            failure_reason=data.get("failure_reason"), sent=self.agent_variables(customer_id),
            summary_key=self.cfg.summary_variable)
        await self.dispatcher.deliver(out)
        await self._follow_up(customer_id, data.get("status") or "failed")
        log.info("Sarvam call result for %s: %s", customer_id, data.get("status"))
        return {"ok": True}
