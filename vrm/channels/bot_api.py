"""Bot to bot: another bot or AI agent holds the conversation with the Virtual RM on a customer's behalf.

For example the lender's own app assistant, a partner's chatbot, or the customer's AI assistant. The bot platform
has an agent key (AGENT_KEYS="name:key,name2:key2"). Each conversation is opened with the application's link token,
the same key the customer holds, so a bot reaches only an application its customer (or the lender's system) gave it.
Its messages join the application's one history, marked as written through a bot; the RM sees them, can take over
the conversation, and the bot then gets the RM's replies.

  POST /agents/v1/conversations                       {"token"}   open (or resume): conversation id and messages
  GET  /agents/v1/conversations/{id}/messages?after=n             new messages: reminders, the RM's replies
  POST /agents/v1/conversations/{id}/messages         {"text"}    say something; the reply comes back at once
  POST /agents/v1/conversations/{id}/choices          {"value"}   press one of the offered buttons
  POST /agents/v1/conversations/{id}/documents        file body   send a document; the check comes back

Bots answering bots can loop, so: a message that repeats the Virtual RM's own last message (an echo) is ignored;
the same message three times in a row pauses the bot and brings in the RM; at most 20 messages a minute (429).
"""
from __future__ import annotations

import hmac
import logging
import os
import re
import time
from collections import defaultdict, deque
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request, Security
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel, ConfigDict, Field

from vrm.channels.dispatch import Dispatcher
from vrm.channels.webchat import conversation_state, last_event_id, MAX_FILE_BYTES, MEDIA
from vrm.core import links
from vrm.core.engine import Engine, Outbound

log = logging.getLogger(__name__)
NAME_RE = re.compile(r"^[a-z0-9][a-z0-9-]{1,39}$")
BEARER = HTTPBearer(auto_error=False, scheme_name="AgentKey",
                    description="The bot platform's agent key (AGENT_KEYS), as `Authorization: Bearer <key>`.")


class OpenIn(BaseModel):
    token: str = Field(description="The application's link token: `link.token` from `POST /cases`, or the `t=` part "
                                   "of the customer's chat link.")


class SayIn(BaseModel):
    text: str = Field(min_length=1, max_length=2000, examples=["Why do you need my PAN?"])


class ChoiceIn(BaseModel):
    value: str = Field(description="The `value` of one of the `options` offered.", examples=["consent:yes"])


class MessageOut(BaseModel):
    model_config = ConfigDict(populate_by_name=True)
    id: int
    sender: str = Field(alias="from", description="customer (this bot, or the customer on another channel), agent "
                                                  "(the Virtual RM) or rm (a person at the lender).")
    kind: str
    text: str
    at: str


class OptionOut(BaseModel):
    label: str
    value: str


class ConversationOut(BaseModel):
    conversation_id: str = Field(description="Use it in the other calls (it is the application's URID).")
    client: str
    case: dict[str, Any] | None
    progress: dict[str, Any] | None = Field(description="Steps and documents, as the customer's chat shows them.")
    messages: list[MessageOut]
    last_id: int = Field(description="Pass as `after` to get only newer messages.")
    options: list[OptionOut] = Field(description="Buttons on offer; answer with /choices.")
    accepts_files: bool = Field(description="Documents can be sent now.")
    with_person: str | None = Field(description="Set while an RM answers instead of the Virtual RM.")


def parse_keys(spec: str) -> dict[str, str]:
    """AGENT_KEYS="sbi-app:KEY,partner-bot:KEY" -> {name: key}. Names: lowercase letters, digits, hyphens."""
    keys = {}
    for part in filter(None, (p.strip() for p in (spec or "").split(","))):
        name, _, key = part.partition(":")
        if NAME_RE.match(name) and len(key) >= 16:
            keys[name] = key
        else:
            log.warning("ignoring an AGENT_KEYS entry: names are lowercase (a-z, 0-9, -), keys at least 16 characters")
    return keys


class AgentChannel:
    prefix = "ag"

    def __init__(self, engine: Engine, dispatcher: Dispatcher, secret: str, keys: dict[str, str], *,
                 per_minute: int = 20, repeats: int = 3, clock=time.monotonic):
        if not secret or not keys:
            raise ValueError("the agent API needs the link secret and at least one agent key")
        self.engine, self.dispatcher, self.secret, self.keys = engine, dispatcher, secret, keys
        self.per_minute, self.repeats, self.clock = per_minute, repeats, clock
        self.sent: dict[str, deque] = defaultdict(deque)                         # address -> recent send times
        self.said: dict[str, deque] = defaultdict(lambda: deque(maxlen=repeats))  # address -> recent texts
        self.router = self._routes()

    @classmethod
    def from_env(cls, engine: Engine, dispatcher: Dispatcher, secret: str) -> "AgentChannel | None":
        keys = parse_keys(os.environ.get("AGENT_KEYS", ""))
        return cls(engine, dispatcher, secret, keys) if keys and secret else None

    # ---------------------------------------------------------------- outbound: messages already sit in the timeline
    async def send(self, local_id: str, msg: Outbound, *, to_rm: bool) -> None:
        """Bots read new messages with GET .../messages?after=n, so nothing is pushed."""

    # ---------------------------------------------------------------- helpers
    def agent_for(self, given: str) -> str | None:
        for name, key in self.keys.items():
            if hmac.compare_digest(given.encode(), key.encode()):
                return name
        return None

    def owned(self, agent: str, urid: str) -> str | None:
        """The bot's address for this application, if the bot opened it with the link token (else None)."""
        address = f"ag:{agent}:{urid}"
        case = self.engine.store.get_case_by_urid(urid) if urid else None
        return address if case and self.engine.store.case_id(address) == case.customer_id else None

    def _address(self, agent: str, conversation_id: str) -> str:
        address = self.owned(agent, conversation_id)
        if not address:
            raise HTTPException(404, "no such conversation for this agent: open it with the application's token")
        return address

    async def join(self, agent: str, token: str) -> str:
        """Open (or resume) the bot's conversation for the application the link token names; returns its address.
        Shared by the REST agent API and A2A (vrm/channels/a2a.py)."""
        store, engine = self.engine.store, self.engine
        urid = links.read_bind_token(self.secret, token)
        case = store.get_case_by_urid(urid) if urid else None
        if not case:
            raise HTTPException(400, "This token is invalid or has expired.")
        address = f"ag:{agent}:{urid}"
        first = store.case_id(address) != case.customer_id
        out = engine.bind(urid, address, None)
        case = store.get_case_by_urid(urid)  # binding may have made this address the case's own
        if store.case_id(address) != case.customer_id:
            raise HTTPException(409, out[0].text if out else "This conversation cannot be opened.")
        if first:
            store.log(case.customer_id, "system", "agent", f"{agent} (a bot) joined the conversation for the "
                                                           "customer", engine.clock())
        await self.dispatcher.deliver(out)
        return address

    async def say(self, agent: str, address: str, text: str) -> None:
        """A message from the bot, as if the customer typed it, behind the loop guards (raises HTTPException)."""
        refusal, alerts = self._guard(agent, address, text)
        await self.dispatcher.deliver(alerts)
        if refusal:
            raise refusal
        await self.dispatcher.deliver(await self.engine.on_text(address, text, kind="bot"))

    async def choose(self, agent: str, address: str, value: str) -> None:
        """Press one of the offered buttons for the customer (raises HTTPException 409 if it is not on offer)."""
        store, engine = self.engine.store, self.engine
        label = dict((v, lbl) for lbl, v in engine.current_options(address)).get(value)
        if label is None:
            raise HTTPException(409, "That option is not on offer now.")
        cid = store.case_id(address)
        if value.startswith("consent:"):
            store.log(cid, "system", "agent", f"{agent} (a bot) answered the consent question for the customer: "
                                              f"{label}", engine.clock())
        else:
            store.log(cid, "in", "choice", label, engine.clock())
        await self.dispatcher.deliver(await engine.on_choice(address, value))

    async def upload(self, address: str, data: bytes, media_type: str, filename: str = "document") -> None:
        """A document sent by the bot, checked like one the customer sends (raises HTTPException 413 / 415)."""
        if media_type not in MEDIA:
            raise HTTPException(415, "Send a PDF, JPEG, PNG or WEBP file.")
        if len(data) > MAX_FILE_BYTES:
            raise HTTPException(413, "That file is larger than 10 MB.")
        await self.dispatcher.deliver(await self.engine.on_file(address, data, media_type, Path(filename).name[:120]))

    def _out(self, address: str, after: int) -> dict:
        return {"conversation_id": address.rsplit(":", 1)[1]} | conversation_state(self.engine, address, after)

    def _guard(self, agent: str, address: str, text: str) -> tuple[HTTPException | None, list[Outbound]]:
        """Keep two bots from talking in circles (see the module docstring): (the refusal or None, RM alerts)."""
        now = self.clock()
        recent = self.sent[address]
        while recent and now - recent[0] > 60:
            recent.popleft()
        if len(recent) >= self.per_minute:
            return HTTPException(429, f"at most {self.per_minute} messages a minute per conversation"), []
        recent.append(now)
        cid = self.engine.store.case_id(address)
        norm = " ".join(text.lower().split())
        last_out = next((r["text"] for r in reversed(self.engine.store.timeline(cid))
                         if r["direction"] == "out" and r["kind"] in ("text", "nudge", "outreach")), None)
        if last_out and norm == " ".join(last_out.lower().split()):
            self.engine.store.log(cid, "system", "bot-guard", f"Ignored a message from {agent} (a bot) that repeated "
                                                             "the Virtual RM's last message", self.engine.clock())
            return HTTPException(409, "ignored: this repeats the Virtual RM's last message"), []
        said = self.said[address]
        said.append(norm)
        if len(said) == self.repeats and len(set(said)) == 1:
            reason = f"{agent} (a bot) sent the same message {self.repeats} times; it is paused until you step in"
            case = self.engine.store.get_case(cid)
            alerts = self.engine._escalate(cid, reason, self.engine.clock()) if reason not in case.rm_reasons else []
            return HTTPException(429, "paused: the same message again and again; the RM has been asked to step in"), alerts
        return None, []

    # ---------------------------------------------------------------- API
    def _routes(self) -> APIRouter:
        engine = self.engine

        def agent(cred: HTTPAuthorizationCredentials | None = Security(BEARER)) -> str:
            name = self.agent_for(cred.credentials if cred else "")
            if not name:
                raise HTTPException(401, "invalid agent key")
            return name

        r = APIRouter(prefix="/agents/v1/conversations", tags=["Agents (bot to bot)"],
                      responses={401: {"description": "Missing or wrong agent key."},
                                 404: {"description": "No such conversation for this agent."}})
        model = {"response_model": ConversationOut, "response_model_by_alias": True}

        @r.post("", summary="Open (or resume) a conversation for a customer", **model)
        async def open_(body: OpenIn, name: str = Depends(agent)) -> dict:
            """Joins the application's conversation as a bot speaking for the customer. Calling it again resumes."""
            return self._out(await self.join(name, body.token), 0)

        @r.get("/{conversation_id}/messages", summary="New messages since `after`", **model)
        def messages(conversation_id: str, after: int = 0, name: str = Depends(agent)) -> dict:
            """Reminders and the RM's replies arrive here too: poll with the last `last_id` you saw."""
            return self._out(self._address(name, conversation_id), after)

        @r.post("/{conversation_id}/messages", summary="Send a message; the reply comes back at once",
                responses={409: {"description": "Ignored: it repeats the Virtual RM's last message."},
                           429: {"description": "Too many messages, or the same one again and again: the bot is "
                                                "paused and the RM is asked to step in."}}, **model)
        async def say(conversation_id: str, body: SayIn, name: str = Depends(agent)) -> dict:
            """Handled exactly like the customer typing it. Answers (and questions about documents) come back in
            `messages`; while an RM has taken over, the RM answers instead (`with_person`)."""
            address = self._address(name, conversation_id)
            before = last_event_id(engine, address)
            await self.say(name, address, body.text.strip())
            return self._out(address, before)

        @r.post("/{conversation_id}/choices", summary="Press one of the offered buttons", **model)
        async def choose(conversation_id: str, body: ChoiceIn, name: str = Depends(agent)) -> dict:
            address = self._address(name, conversation_id)
            before = last_event_id(engine, address)
            await self.choose(name, address, body.value)
            return self._out(address, before)

        @r.post("/{conversation_id}/documents", summary="Send a document: the body is the file, Content-Type its type",
                responses={413: {"description": "Larger than 10 MB."}, 415: {"description": "Not PDF, JPEG, PNG or WEBP."}},
                **model)
        async def document(conversation_id: str, request: Request, filename: str = "document",
                           name: str = Depends(agent)) -> dict:
            """Checked like a document the customer sends; the result comes back in `messages`."""
            address = self._address(name, conversation_id)
            media_type = (request.headers.get("content-type") or "").split(";")[0].strip().lower()
            before = last_event_id(engine, address)
            await self.upload(address, await request.body(), media_type, filename)
            return self._out(address, before)

        return r
