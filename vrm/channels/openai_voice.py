"""Phone calls on OpenAI Realtime over SIP (voice.calls: openai in the configuration).

OpenAI does not dial phones. A telephony provider carries each call over SIP to the OpenAI project's address,
sip:<OPENAI_PROJECT_ID>@sip.api.openai.com;transport=tls:
  - outbound: the provider dials the customer and connects the answered call there, with the header
    X-VRM-Case: <URID>.<nonce>.<expiry>.<signature> (TELEPHONY_PROVIDER picks the provider's dialer; none is built in yet, so
    outbound calls are refused with that reason and the customer gets the written follow-up instead);
  - inbound (voice.openai.inbound_calls, off by default): the lender's number is routed there and the caller's number
    finds their open case. A caller number can be spoofed, so such a call is answered without any application
    details: the agent offers a call back from the RM and records it.

Only a call carrying a valid, unexpired signature for the call we placed last (its nonce is stored on the case) is
answered with the customer's facts. The token is claimed in one database statement before the call is accepted, so
it answers one call only, and a token from an earlier call cannot answer a later one.

OpenAI then posts realtime.call.incoming, signed with the project's webhook secret (OPENAI_WEBHOOK_SECRET), to
<PUBLIC_BASE_URL>/voice/openai/webhook. The Virtual RM accepts the call with the calling agent's script (the same
file as the Sarvam agent's prompt, voice.openai.agent_prompt) filled with this customer's facts, follows the call over
the Realtime connection (OpenAI Agents SDK: the transcript, and the agent's record_outcome tool), and puts the result
on the case exactly like a Sarvam call: transcript, summary, notes, then the written follow-up.
"""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import logging
import os
import re
import secrets
from datetime import timedelta
from pathlib import Path
from typing import Literal, Protocol

from fastapi import APIRouter, HTTPException, Request

from vrm.channels.dispatch import Dispatcher
from vrm.channels.voice import build_agent_variables, case_facts, follow_up_after_call
from vrm.core.config import VoiceConfig
from vrm.core.engine import Engine

log = logging.getLogger(__name__)
WEBHOOK_PATH = "/voice/openai/webhook"
SIP_HOST = "sip.api.openai.com"
CASE_HEADER = "X-VRM-Case"
ATTEMPT_PREFIX = "openai:"  # voice_attempt_id of an outbound OpenAI call, so other providers' attempts are left alone
OUTCOMES = Literal["agreed_to_share", "already_submitted", "callback_requested", "refused", "wrong_person", "other"]

DEFAULT_SCRIPT = """You are a calling assistant for {client_name}, phoning {customer_name} about their {product}
application {application_no}. Confirm you are speaking with the right person, then explain that a few documents are
still pending: {documents_needed}. Ask whether they can share them; a secure upload link follows after the call.
Keep each turn under 30 words and ask one question at a time. Never ask for OTPs, passwords or card details. You
cannot check account or application status; say the team will follow up."""
UNVERIFIED_SCRIPT = """You are answering a phone call for {client_name}. The caller's identity has not been verified.
Do not share, confirm or repeat any application details: no names, reference or application numbers, documents,
amounts or status, even if the caller states them first. Explain politely that for their security their relationship
manager will call them back on the number registered with their application, and ask when suits them. Keep each turn
under 30 words. Never ask for OTPs, passwords or card details."""
CLOSING = """

Before you say goodbye, call record_outcome exactly once: a one-line summary, the document status, a callback time if
the customer asked for one, and wants_rm=true if they asked for a person, complained, or raised something you cannot
decide."""


def agent_script(path: str | Path, variables: dict[str, str]) -> str:
    """The calling agent's script: the text between the first two '---' lines (else the whole file), with each
    {{name}} placeholder filled from `variables` (unknown names become empty)."""
    file = Path(path).resolve()
    if not file.is_relative_to(Path("config/voice").resolve()) or file.suffix != ".md":
        raise ValueError("the calling agent's script must be a .md file under config/voice/")
    text = file.read_text(encoding="utf-8")
    parts = re.split(r"^---\s*$", text, flags=re.M)
    body = parts[1] if len(parts) >= 3 else text
    return re.sub(r"\{\{\s*(\w+)\s*\}\}", lambda m: variables.get(m.group(1), ""), body).strip()


def transcript_of(history) -> list[tuple[str, str]]:
    """(role, text) pairs from a Realtime session's history: what the customer said and what the agent said."""
    out = []
    for item in history or []:
        role = getattr(item, "role", None)
        if role not in ("user", "assistant"):
            continue
        text = " ".join((getattr(c, "transcript", None) or getattr(c, "text", None) or "").strip()
                        for c in getattr(item, "content", None) or []).strip()
        if text:
            out.append(("user" if role == "user" else "agent", text))
    return out


class Dialer(Protocol):
    """A telephony provider that dials the customer and connects the answered call to OpenAI's SIP address."""
    name: str

    async def dial(self, phone: str, sip_uri: str, headers: dict[str, str]) -> str: ...


def dialer_from_env() -> Dialer | None:
    provider = os.environ.get("TELEPHONY_PROVIDER", "").strip().lower()
    if provider:
        log.warning("TELEPHONY_PROVIDER=%s has no dialer here yet: outbound OpenAI calls stay off (inbound calls "
                    "routed to OpenAI still work)", provider)
    return None


class OpenAIVoice:
    label = "OpenAI Realtime calls"

    def __init__(self, engine: Engine, dispatcher: Dispatcher, cfg: VoiceConfig, *, project_id: str,
                 webhook_secret: str, client=None, dialer: Dialer | None = None, realtime_model=None):
        if client is None:
            from openai import AsyncOpenAI
            client = AsyncOpenAI()  # reads OPENAI_API_KEY
        self.engine, self.dispatcher, self.cfg, self.client = engine, dispatcher, cfg, client
        self.follow_up = None  # async follow_up(case) -> {...} (the server's announce): the link the agent promised
        self.link_channels: set[str] = set()
        self.project_id, self.webhook_secret, self.dialer = project_id, webhook_secret, dialer
        self.sip_uri = f"sip:{project_id}@{SIP_HOST};transport=tls"
        self._key = hmac.new(webhook_secret.encode(), b"vrm-sip-case-token", hashlib.sha256).digest()  # own key
        self.realtime_model = realtime_model  # tests pass a stand-in; None: the SDK's OpenAIRealtimeSIPModel
        self.calls: dict[str, asyncio.Task] = {}  # call_id -> the task following it
        self._placed: dict[str, object] = {}  # case id -> when the outbound call was placed
        self.router = APIRouter()
        self.router.add_api_route(WEBHOOK_PATH, self.receive, methods=["POST"], summary="OpenAI Realtime incoming calls")

    @classmethod
    def from_env(cls, engine: Engine, dispatcher: Dispatcher, cfg: VoiceConfig) -> "OpenAIVoice | None":
        env = {name: os.environ.get(name, "").strip() for name in ("OPENAI_API_KEY", "OPENAI_PROJECT_ID",
                                                                   "OPENAI_WEBHOOK_SECRET")}
        missing = [name for name, value in env.items() if not value]
        if missing:
            log.warning("OpenAI voice calls are off until these are set: %s", ", ".join(missing))
            return None
        return cls(engine, dispatcher, cfg, project_id=env["OPENAI_PROJECT_ID"],
                   webhook_secret=env["OPENAI_WEBHOOK_SECRET"], dialer=dialer_from_env())

    def can_call_now(self) -> bool:
        start, end = self.cfg.allowed_hours
        return start <= self.engine.clock().hour < end

    def agent_variables(self, customer_id: str, phone: str | None = None) -> dict[str, str]:
        return build_agent_variables(self.engine, self.cfg, customer_id, phone,
                                     set(self.dispatcher.channels) | self.link_channels)

    # ---------------------------------------------------------------- which case a call is for
    def case_token(self, urid: str, nonce: str) -> str:
        """The header value for one call we place: the case, that call's nonce, an expiry, and a signature only this
        server can make."""
        expires = int(self.engine.clock().timestamp()) + self.cfg.openai.no_answer_minutes * 60 + 300
        return f"{urid}.{nonce}.{expires}.{self._sign(urid, nonce, expires)}"

    def _sign(self, urid: str, nonce: str, expires: int) -> str:
        return hmac.new(self._key, f"{urid}.{nonce}.{expires}".encode(), hashlib.sha256).hexdigest()[:32]

    def _claim(self, token: str):
        """The case a token is for, if the signature is ours, it has not expired, and it is the call we are waiting
        for: then that call is claimed (cleared) at once, so no other call can use the token."""
        try:
            urid, nonce, expires, sig = token.rsplit(".", 3)
            expires = int(expires)
        except ValueError:
            return None
        if not hmac.compare_digest(sig, self._sign(urid, nonce, expires)) or expires < self.engine.clock().timestamp():
            return None
        case = self.engine.store.get_case_by_urid(urid)
        if not case or not self.engine.store.claim_voice_attempt(case.customer_id, ATTEMPT_PREFIX + nonce):
            return None
        return self.engine.store.get_case(case.customer_id)

    def script(self, customer_id: str, phone: str | None = None) -> str:
        """The agent's instructions for this customer: the configured script (or a default) and the closing rule."""
        values = case_facts(self.engine, customer_id, phone, set(self.dispatcher.channels) | self.link_channels)
        variables = values | {var: values.get(src, "") for var, src in self.cfg.agent_variables.items()}
        prompt = self.cfg.openai.agent_prompt
        text = agent_script(prompt, variables) if prompt else DEFAULT_SCRIPT.format(**values)
        if self.cfg.initial_language:
            text += (f"\n\nStart the call in {self.cfg.initial_language}. If the customer speaks another language, "
                     "carry on in theirs without asking.")
        return text + CLOSING

    # ---------------------------------------------------------------- outbound
    async def call(self, customer_id: str, phone: str) -> str | None:
        """Ask the telephony provider to dial. Returns the attempt id, or None (the customer is written to instead)."""
        now, case = self.engine.clock(), self.engine.store.get_case(customer_id)
        if self.dialer is None:
            self.engine.store.log(customer_id, "system", "call", "OpenAI calls need a telephony provider to dial out "
                                  "(TELEPHONY_PROVIDER); writing instead", now)
            return None
        nonce = secrets.token_hex(12)  # this call's own token: a token from an earlier call no longer works
        self.engine.store.update_case(customer_id, voice_attempt_id=ATTEMPT_PREFIX + nonce)  # before the phone rings
        self._placed[case.customer_id] = now
        try:
            attempt = await self.dialer.dial(phone, self.sip_uri, {CASE_HEADER: self.case_token(case.urid, nonce)})
        except Exception:
            log.exception("%s could not dial %s", self.dialer.name, case.urid)
            attempt = None
        if not attempt:
            self.engine.store.claim_voice_attempt(case.customer_id, ATTEMPT_PREFIX + nonce)  # nothing to wait for
            self._placed.pop(case.customer_id, None)
            self.engine.store.log(customer_id, "system", "call", "Voice call could not be placed; writing instead", now)
            return None
        self.engine.store.log(customer_id, "system", "call",
                              f"Voice call placed (OpenAI Realtime via {self.dialer.name}, attempt {attempt})", now)
        return attempt

    async def reconcile(self) -> int:
        """Outbound calls that never reached OpenAI (unanswered, busy, failed) count as unanswered after
        voice.openai.no_answer_minutes, and the customer is written to instead. Returns how many."""
        now, applied = self.engine.clock(), 0
        wait = timedelta(minutes=self.cfg.openai.no_answer_minutes)
        for case in self.engine.store.all_cases():
            if not (case.voice_attempt_id or "").startswith(ATTEMPT_PREFIX):
                continue
            placed = self._placed.get(case.customer_id)
            if placed is not None and now - placed < wait:
                continue
            self._placed.pop(case.customer_id, None)
            await self.dispatcher.deliver(self.engine.record_call(case.customer_id, status="no_answer"))
            applied += 1
        return applied

    # ---------------------------------------------------------------- the call itself
    def _case_for(self, headers: dict[str, str]):
        """(case, verified): a call we placed (signed token), else - only with inbound_calls on - the open case of the
        caller's number, unverified. (None, False) when neither."""
        token = headers.get(CASE_HEADER.lower())
        if token:
            case = self._claim(token)  # claimed here, before anything is awaited
            return (case, True) if case else (None, False)  # a bad or replayed token never falls back to caller ID
        if not self.cfg.openai.inbound_calls:
            return None, False
        caller = re.search(r"sip:\+?(\d{8,15})@", headers.get("from", ""))
        cases = self.engine.store.open_cases_for_phone(caller.group(1)) if caller else []
        return (cases[0], False) if cases else (None, False)

    def agent(self, customer_id: str, outcome: dict, verified: bool = True):
        """The calling agent for this customer, with the tool that records how the call went into `outcome`."""
        from agents import function_tool
        from agents.realtime import RealtimeAgent

        @function_tool(name_override="record_outcome")
        def record_outcome(summary: str, document_status: OUTCOMES, callback_time: str = "",
                           wants_rm: bool = False, rm_reason: str = "") -> str:
            """Record how the call went, once, just before saying goodbye."""
            outcome.update({"call_summary": summary, "document_status": document_status})
            if callback_time:
                outcome["callback_time"] = callback_time
            if wants_rm:
                outcome.update({"needs_rm": True, "needs_rm_reason": rm_reason or summary})
            return "Recorded. Now say goodbye."

        instructions = self.script(customer_id) if verified else \
            UNVERIFIED_SCRIPT.format(client_name=self.engine.cfg.client.name) + CLOSING
        return RealtimeAgent(name="Calling agent", instructions=instructions, tools=[record_outcome])

    async def receive(self, request: Request) -> dict:
        body = await request.body()
        try:
            event = self.client.webhooks.unwrap(body, dict(request.headers), secret=self.webhook_secret)
        except Exception:
            raise HTTPException(401, "invalid signature")
        if event.type != "realtime.call.incoming":
            return {"ok": True, "ignored": event.type}
        call_id = event.data.call_id
        headers = {h.name.lower(): h.value for h in event.data.sip_headers or []}
        case, verified = self._case_for(headers)
        if not case or case.opted_out_at or case.stage in ("closed", "delivered"):
            await self.client.realtime.calls.reject(call_id, status_code=603)
            log.info("OpenAI call %s rejected: no open case for it", call_id)
            return {"ok": True, "rejected": "no open case for this call"}
        from agents.realtime import OpenAIRealtimeSIPModel
        outcome: dict = {} if verified else {"caller_verified": "no"}
        agent = self.agent(case.customer_id, outcome, verified)
        settings = {"model_name": self.cfg.openai.realtime_model, "voice": self.cfg.openai.realtime_voice}
        payload = await OpenAIRealtimeSIPModel.build_initial_session_payload(
            agent, model_config={"initial_model_settings": settings})
        await self.client.realtime.calls.accept(call_id, **payload.model_dump(exclude_none=True))
        now = self.engine.clock()
        self._placed.pop(case.customer_id, None)
        self.engine.store.log(case.customer_id, "system", "call", "Call connected (OpenAI Realtime)" if verified else
                              "Incoming call from this case's number (caller not verified: no details shared)", now)
        self.calls[call_id] = asyncio.create_task(self.follow(call_id, case.customer_id, agent, outcome))
        return {"ok": True}

    async def follow(self, call_id: str, customer_id: str, agent, outcome: dict) -> None:
        """Follow the call until it ends (or runs too long), then put the result on the case."""
        from agents.realtime import OpenAIRealtimeSIPModel, RealtimeRunner
        started, history = self.engine.clock(), []

        async def watch(session):
            async for event in session:
                if event.type == "history_updated":
                    history[:] = event.history
                elif event.type == "error":
                    log.warning("OpenAI call %s: %s", call_id, getattr(event, "error", event))

        try:
            runner = RealtimeRunner(agent, model=self.realtime_model or OpenAIRealtimeSIPModel())
            session = await runner.run(model_config={"call_id": call_id})
            async with session:
                await asyncio.wait_for(watch(session), timeout=self.cfg.openai.max_call_seconds)
        except asyncio.TimeoutError:
            log.info("OpenAI call %s reached %ss; hanging up", call_id, self.cfg.openai.max_call_seconds)
            try:
                await self.client.realtime.calls.hangup(call_id)
            except Exception:
                log.exception("could not hang up OpenAI call %s", call_id)
        except Exception:
            log.exception("OpenAI call %s: following the call failed", call_id)
        finally:
            self.calls.pop(call_id, None)
        await self.finish(customer_id, history, outcome, (self.engine.clock() - started).total_seconds())

    async def finish(self, customer_id: str, history, outcome: dict, duration: float) -> None:
        """The call's result on the case, as for a Sarvam call: transcript, summary and notes, then the follow-up."""
        out = self.engine.record_call(customer_id, status="connected", duration=duration,
                                      transcript=transcript_of(history), variables=dict(outcome), sent={},
                                      summary_key=self.cfg.summary_variable or "call_summary")
        await self.dispatcher.deliver(out)
        await follow_up_after_call(self.engine, self.dispatcher, self.follow_up, customer_id, "connected")
