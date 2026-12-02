"""A2A (Agent2Agent) protocol 1.0 server, JSON-RPC binding: any A2A agent can speak for a customer.

  GET  /.well-known/agent-card.json   the Agent Card: who this agent is, its skills, how to authenticate
  POST /a2a/v1                        JSON-RPC 2.0: SendMessage, GetTask, ListTasks, CancelTask

It is the agent API (vrm/channels/bot_api.py) in the open standard's shape: the same agent keys (Bearer), the same
link-token binding, the same history and the same loop guards.

How the conversation maps onto A2A:
- One Task per loan application and agent. Its contextId is the application's URID; its id is "task-<URID>".
- The first SendMessage carries the application's link token: in message or request metadata as
  `applicationToken`, in a data part {"applicationToken": ...}, or as the customer's chat link inside the text.
  The reply is the Task; continue it with its taskId (and contextId), as A2A's multi-turn flow describes.
- Task state follows the application: TASK_STATE_INPUT_REQUIRED while the Virtual RM (or an RM who took over) waits
  for the customer; TASK_STATE_WORKING once every document is in and the lender is processing; TASK_STATE_COMPLETED
  when delivered or complete; TASK_STATE_CANCELED when closed. A terminal task takes no more messages
  (UnsupportedOperationError); a message with only the contextId still gets an answer, as a Message.
- status.message holds what the Virtual RM said since the customer's last message, with the buttons on offer as a
  data part {"options": [...]} (answer one with a data part {"choice": value}, or in words). The history is the
  conversation; the "application-status" artifact is the checklist the customer's chat shows.
- Documents: file parts with inline bytes (`raw`, base64) and a mediaType of PDF, JPEG, PNG or WEBP. Parts that only
  give a `url` are refused (ContentTypeNotSupportedError): the server does not fetch addresses it is handed.
- Not offered: streaming (SendStreamingMessage, SubscribeToTask), push notifications and the extended card. Agents
  poll GetTask for reminders and the RM's replies. CancelTask is refused: an agent cannot withdraw a loan
  application (the customer can send STOP; the RM can close the case).
"""
from __future__ import annotations

import base64
import binascii
import hashlib
import json
import re
from datetime import datetime, timezone

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse

from vrm.channels.bot_api import AgentChannel
from vrm.channels.webchat import last_event_id, SHOWN

PROTOCOL_VERSION = "1.0"
METHODS = {"SendMessage", "GetTask", "ListTasks", "CancelTask", "SendStreamingMessage", "SubscribeToTask",
           "CreateTaskPushNotificationConfig", "GetTaskPushNotificationConfig", "ListTaskPushNotificationConfigs",
           "DeleteTaskPushNotificationConfig", "GetExtendedAgentCard"}
TERMINAL = {"TASK_STATE_COMPLETED", "TASK_STATE_CANCELED", "TASK_STATE_FAILED", "TASK_STATE_REJECTED"}
LINK_TOKEN = re.compile(r"[?&]t=([A-Za-z0-9_\-.]+)")
HISTORY_LIMIT, LIST_HISTORY = 50, 10


class RpcError(Exception):
    """A JSON-RPC error: standard codes, A2A codes (-32001...) and -32000 for this server's own guards."""
    REASONS = {-32001: "TASK_NOT_FOUND", -32002: "TASK_NOT_CANCELABLE", -32003: "PUSH_NOTIFICATION_NOT_SUPPORTED",
               -32004: "UNSUPPORTED_OPERATION", -32005: "CONTENT_TYPE_NOT_SUPPORTED", -32009: "VERSION_NOT_SUPPORTED"}

    def __init__(self, code: int, message: str, reason: str | None = None):
        super().__init__(message)
        self.code, self.message, self.reason = code, message, reason or self.REASONS.get(code)

    def body(self, rid) -> dict:
        error = {"code": self.code, "message": self.message}
        if self.reason:
            error["data"] = [{"@type": "type.googleapis.com/google.rpc.ErrorInfo", "reason": self.reason,
                              "domain": "a2a-protocol.org" if self.code in self.REASONS else "vrm.ajoni"}]
        return {"jsonrpc": "2.0", "id": rid, "error": error}


def _utc(dt: datetime | str | None) -> str:
    if isinstance(dt, str):
        dt = datetime.fromisoformat(dt)
    dt = (dt or datetime.now(timezone.utc)).astimezone(timezone.utc)
    return dt.strftime("%Y-%m-%dT%H:%M:%S") + f".{dt.microsecond // 1000:03d}Z"


class A2AServer:
    def __init__(self, channel: AgentChannel, *, base_url: str = "", client_name: str = "", version: str = "0.1.0"):
        self.channel, self.engine = channel, channel.engine
        self.base_url, self.version = base_url.rstrip("/"), version
        self.client_name = client_name or self.engine.cfg.client.name
        self.router = self._routes()

    # ---------------------------------------------------------------- the Agent Card
    def card(self, base: str) -> dict:
        examples_docs = ["Why do you need my PAN?", "I don't have a salary slip", "Which file formats can I send?"]
        return {
            "name": f"{self.client_name} Virtual RM",
            "description": (f"{self.client_name}'s Virtual Relationship Manager for loan applications. It collects "
                            "and checks the applicant's documents, answers questions about them, and hands over to "
                            "a human RM when needed. Open a conversation with the application's link token."),
            "supportedInterfaces": [{"url": f"{base}/a2a/v1", "protocolBinding": "JSONRPC",
                                     "protocolVersion": PROTOCOL_VERSION}],
            "version": self.version,
            "documentationUrl": f"{base}/docs",
            "capabilities": {"streaming": False, "pushNotifications": False, "extendedAgentCard": False},
            "securitySchemes": {"agentKey": {"httpAuthSecurityScheme": {
                "scheme": "Bearer", "description": "The agent key issued to your platform (AGENT_KEYS)."}}},
            "securityRequirements": [{"schemes": {"agentKey": {"list": []}}}],
            "defaultInputModes": ["text/plain", "application/json", "application/pdf", "image/jpeg", "image/png",
                                  "image/webp"],
            "defaultOutputModes": ["text/plain", "application/json"],
            "skills": [
                {"id": "collect-loan-documents", "name": "Collect loan documents",
                 "description": "Takes the applicant through consent, the application questions and the documents "
                                "their loan needs, and checks each document (type, name, months, legibility).",
                 "tags": ["loan", "documents", "kyc", "onboarding"],
                 "examples": ["Here is my PAN card", "I agree", "My salary is 62,000 a month"],
                 "inputModes": ["text/plain", "application/json", "application/pdf", "image/jpeg", "image/png",
                                "image/webp"]},
                {"id": "answer-document-questions", "name": "Answer questions about the documents",
                 "description": "Why each document is needed, what it must show, accepted formats and alternatives, "
                                "privacy, what is still pending and what happens next.",
                 "tags": ["faq", "documents"], "examples": examples_docs},
                {"id": "application-status", "name": "Application status",
                 "description": "What is received, what is still needed, and whether a person has taken over.",
                 "tags": ["status"], "examples": ["What is still pending?"], "outputModes": ["application/json"]},
            ],
        }

    # ---------------------------------------------------------------- tasks
    def _urid(self, address: str) -> str:
        return address.rsplit(":", 1)[1]

    def _state(self, case) -> str:
        if case.stage == "closed":
            return "TASK_STATE_CANCELED"
        if case.stage in ("delivered", "complete"):
            return "TASK_STATE_COMPLETED"
        if case.state == "done" and not case.rm_handler:
            return "TASK_STATE_WORKING"
        return "TASK_STATE_INPUT_REQUIRED"

    def _message(self, row, urid: str) -> dict:
        msg = {"messageId": f"evt-{row['id']}", "contextId": urid, "taskId": f"task-{urid}",
               "role": "ROLE_USER" if row["direction"] == "in" else "ROLE_AGENT",
               "parts": [{"text": row["text"]}]}
        if row["kind"] in ("rm", "bot", "nudge", "file", "voice"):
            msg["metadata"] = {"kind": row["kind"]}  # rm: a person at the lender; bot: written through a bot
        return msg

    def task(self, address: str, history_length: int | None = HISTORY_LIMIT, artifacts: bool = True) -> dict:
        engine = self.engine
        case = engine.store.get_case(address)
        urid = self._urid(address)
        rows = [r for r in engine.store.timeline(address) if r["direction"] in ("in", "out") and r["kind"] in SHOWN]
        last_in = max((i for i, r in enumerate(rows) if r["direction"] == "in"), default=-1)
        said = [r for r in rows[last_in + 1:] if r["direction"] == "out"]
        parts = [{"text": r["text"]} for r in said]
        options = [{"label": label, "value": value} for label, value in engine.current_options(address)]
        if options:
            parts.append({"data": {"options": options}, "mediaType": "application/json"})
        state = self._state(case)
        status = {"state": state, "timestamp": _utc(said[-1]["created_at"] if said else case.last_customer_at)}
        if parts:
            status["message"] = {"messageId": f"status-{urid}-{said[-1]['id'] if said else 0}", "contextId": urid,
                                 "taskId": f"task-{urid}", "role": "ROLE_AGENT", "parts": parts}
        out = {"id": f"task-{urid}", "contextId": urid, "status": status}
        if history_length is None or history_length > 0:
            limit = min(history_length or HISTORY_LIMIT, HISTORY_LIMIT)
            out["history"] = [self._message(r, urid) for r in rows[-limit:]]
        if artifacts:
            product = engine.product(case)
            out["artifacts"] = [{"artifactId": "application-status", "name": "Application status",
                                 "parts": [{"data": {
                                     "urid": case.urid, "applicationNo": case.application_no,
                                     "product": product.name if product else None, "stage": case.stage,
                                     "withPerson": case.rm_handler, "acceptsFiles": case.state in ("collecting", "done"),
                                     "progress": engine.progress(case)}, "mediaType": "application/json"}]}]
        if case.rm_handler:
            out["metadata"] = {"withPerson": case.rm_handler}
        return out

    def _owned_task(self, agent: str, task_id: str) -> str:
        urid = task_id[5:] if isinstance(task_id, str) and task_id.startswith("task-") else ""
        address = self.channel.owned(agent, urid)
        if not address:
            raise RpcError(-32001, "Task not found")
        return address

    # ---------------------------------------------------------------- methods
    def _token(self, params: dict, message: dict) -> tuple[str | None, list[dict]]:
        """The application's link token, from metadata, a data part or a chat link in the text; and the parts that
        remain to be handled. A text carrying the link is used up: its other words are a preamble ("help me with
        this application: <link>"), and the reply is the welcome."""
        for meta in (message.get("metadata") or {}, params.get("metadata") or {}):
            if isinstance(meta, dict) and isinstance(meta.get("applicationToken"), str):
                return meta["applicationToken"], message["parts"]
        rest, token = [], None
        for part in message["parts"]:
            data = part.get("data")
            if token is None and isinstance(data, dict) and isinstance(data.get("applicationToken"), str):
                token = data["applicationToken"]
                continue
            text = part.get("text")
            if token is None and isinstance(text, str) and (m := LINK_TOKEN.search(text)):
                token = m.group(1)
                continue
            rest.append(part)
        return token, rest

    async def send_message(self, agent: str, params: dict) -> dict:
        message = params.get("message")
        if not isinstance(message, dict) or not isinstance(message.get("parts"), list) or not message["parts"] \
                or not message.get("messageId"):
            raise RpcError(-32602, "params.message needs a messageId and at least one part")
        if message.get("role") not in ("ROLE_USER", None):
            raise RpcError(-32602, "messages to this agent come from the user side (ROLE_USER)")
        parts = message["parts"]
        task_id, context_id = message.get("taskId"), message.get("contextId")
        if task_id:
            address = self._owned_task(agent, task_id)
            if context_id and context_id != self._urid(address):
                raise RpcError(-32602, "contextId and taskId do not match")
        elif context_id:
            address = self.channel.owned(agent, context_id)
            if not address:
                raise RpcError(-32602, "Unknown contextId: start with the application's link token")
        else:
            token, parts = self._token(params, message)
            if not token:
                return {"message": {"messageId": f"hint-{message['messageId']}", "role": "ROLE_AGENT", "parts": [{
                    "text": f"I am {self.client_name}'s Virtual RM for loan applications. To start, send the "
                            "customer's chat link, or its token as metadata.applicationToken."}]}}
            try:
                address = await self.channel.join(agent, token)
            except HTTPException as e:
                raise RpcError(-32602, str(e.detail))
        case = self.engine.store.get_case(address)
        terminal = self._state(case) in TERMINAL
        if terminal and task_id:
            raise RpcError(-32004, "This task is finished; send a new message with only the contextId to ask "
                                   "something about it")
        before = last_event_id(self.engine, address)
        for part in parts:
            await self._part(agent, address, part)
        history = (params.get("configuration") or {}).get("historyLength")
        if terminal:  # follow-up questions after the application is finished: the answer, as a Message
            urid = self._urid(address)
            new = [r for r in self.engine.store.timeline(address) if r["id"] > before and r["direction"] == "out"
                   and r["kind"] in SHOWN]
            return {"message": {"messageId": f"evt-{new[-1]['id']}" if new else f"ack-{message['messageId']}",
                                "contextId": urid, "role": "ROLE_AGENT",
                                "parts": [{"text": r["text"]} for r in new] or [{"text": "Noted."}]}}
        return {"task": self.task(address, history if isinstance(history, int) else HISTORY_LIMIT)}

    async def _part(self, agent: str, address: str, part: dict) -> None:
        """One part of the client's message, through the same checks as the REST agent API."""
        if not isinstance(part, dict):
            raise RpcError(-32602, "each part must be an object")
        data = part.get("data")
        if isinstance(part.get("text"), str):
            if not part["text"].strip():
                return
            try:
                await self.channel.say(agent, address, part["text"].strip()[:2000])
            except HTTPException as e:  # the loop guards: too fast, an echo, or the same message again and again
                raise RpcError(-32000, str(e.detail), "RATE_LIMITED" if e.status_code == 429 else "IGNORED")
        elif isinstance(part.get("raw"), str):
            try:
                content = base64.b64decode(part["raw"], validate=True)
            except (binascii.Error, ValueError):
                raise RpcError(-32602, "raw must be base64")
            try:
                await self.channel.upload(address, content, (part.get("mediaType") or "").lower(),
                                          part.get("filename") or "document")
            except HTTPException as e:
                if e.status_code == 415:
                    raise RpcError(-32005, "Documents must be PDF, JPEG, PNG or WEBP (mediaType)")
                raise RpcError(-32602, str(e.detail))
        elif "url" in part:
            raise RpcError(-32005, "Send documents inline (raw); this agent does not fetch URLs")
        elif isinstance(data, dict) and isinstance(data.get("choice"), str):
            try:
                await self.channel.choose(agent, address, data["choice"])
            except HTTPException as e:
                raise RpcError(-32602, str(e.detail))
        elif isinstance(data, dict) and "applicationToken" in data:
            return  # the token of a conversation that is already open
        else:
            raise RpcError(-32602, "Unsupported part: send text, a document (raw + mediaType) or "
                                   "{\"data\": {\"choice\": value}}")

    def list_tasks(self, agent: str, params: dict) -> dict:
        store = self.engine.store
        prefix = f"ag:{agent}:"
        addresses = [r[0] for r in store.db.execute(
            "SELECT address FROM case_addresses WHERE address LIKE ? UNION "
            "SELECT customer_id FROM cases WHERE customer_id LIKE ?", (prefix + "%", prefix + "%"))]
        try:
            size = max(1, min(int(params.get("pageSize") or 50), 100))
            offset = int(params.get("pageToken") or 0)
        except (TypeError, ValueError):
            raise RpcError(-32602, "pageSize and pageToken must be numbers")
        history = params.get("historyLength")
        tasks = []
        for address in addresses:
            if not self.channel.owned(agent, self._urid(address)):
                continue
            t = self.task(address, history if isinstance(history, int) else LIST_HISTORY,
                          artifacts=bool(params.get("includeArtifacts")))
            if params.get("contextId") and t["contextId"] != params["contextId"]:
                continue
            if params.get("status") and t["status"]["state"] != params["status"]:
                continue
            tasks.append(t)
        tasks.sort(key=lambda t: t["status"]["timestamp"], reverse=True)
        page = tasks[offset:offset + size]
        return {"tasks": page, "nextPageToken": str(offset + size) if offset + size < len(tasks) else "",
                "pageSize": size, "totalSize": len(tasks)}

    async def call(self, agent: str, method: str, params: dict) -> dict:
        if method == "SendMessage":
            return await self.send_message(agent, params)
        if method == "GetTask":
            history = params.get("historyLength")
            return self.task(self._owned_task(agent, params.get("id")),
                             history if isinstance(history, int) else HISTORY_LIMIT)
        if method == "ListTasks":
            return self.list_tasks(agent, params)
        if method == "CancelTask":
            self._owned_task(agent, params.get("id"))
            raise RpcError(-32002, "A loan application cannot be cancelled by an agent: the customer can send STOP, "
                                   "and the RM can close the case")
        if method in ("SendStreamingMessage", "SubscribeToTask", "GetExtendedAgentCard"):
            raise RpcError(-32004, f"{method} is not offered by this agent (see its Agent Card capabilities)")
        if method in METHODS:  # push notification configuration
            raise RpcError(-32003, "Push notifications are not offered: poll GetTask")
        raise RpcError(-32601, "Method not found")

    # ---------------------------------------------------------------- HTTP
    def _routes(self) -> APIRouter:
        r = APIRouter(tags=["Agents (bot to bot)"])

        @r.get("/.well-known/agent-card.json", summary="A2A Agent Card")
        def agent_card(request: Request) -> JSONResponse:
            """Discovery for A2A clients: identity, skills, the JSON-RPC endpoint and how to authenticate."""
            card = self.card(self.base_url or str(request.base_url).rstrip("/"))
            body = json.dumps(card, separators=(",", ":"))
            return JSONResponse(card, headers={"Cache-Control": "public, max-age=300",
                                               "ETag": '"' + hashlib.sha256(body.encode()).hexdigest()[:16] + '"'})

        @r.post("/a2a/v1", summary="A2A 1.0 JSON-RPC endpoint (SendMessage, GetTask, ListTasks, CancelTask)")
        async def rpc(request: Request) -> JSONResponse:
            """JSON-RPC 2.0, A2A 1.0 method names. `Authorization: Bearer <agent key>`; `A2A-Version: 1.0`."""
            try:
                req = json.loads(await request.body())
            except (ValueError, UnicodeDecodeError):
                return JSONResponse(RpcError(-32700, "Invalid JSON payload").body(None))
            rid = req.get("id") if isinstance(req, dict) else None
            if not isinstance(req, dict) or req.get("jsonrpc") != "2.0" or not isinstance(req.get("method"), str):
                return JSONResponse(RpcError(-32600, "Request payload validation error").body(rid))
            auth = request.headers.get("authorization", "")
            agent = self.channel.agent_for(auth[7:].strip()) if auth[:7].lower() == "bearer " else None
            if not agent:
                return JSONResponse(RpcError(-32600, "Missing or invalid agent key", "UNAUTHENTICATED").body(rid),
                                    status_code=401, headers={"WWW-Authenticate": 'Bearer realm="a2a"'})
            version = (request.headers.get("a2a-version") or request.query_params.get("A2A-Version") or "").strip()
            if version and version.split(".")[:2] != ["1", "0"] or (not version and req["method"] not in METHODS):
                return JSONResponse(RpcError(-32009, "This agent speaks A2A 1.0: send A2A-Version: 1.0 and the 1.0 "
                                                     "method names").body(rid))
            params = req.get("params") or {}
            if not isinstance(params, dict):
                return JSONResponse(RpcError(-32602, "params must be an object").body(rid))
            try:
                result = await self.call(agent, req["method"], params)
            except RpcError as e:
                return JSONResponse(e.body(rid))
            return JSONResponse({"jsonrpc": "2.0", "id": rid, "result": result})

        return r
