"""A2A 1.0 (JSON-RPC binding): checked with the official a2a-sdk - its client drives the server end to end, and every
card, task and message is parsed strictly against the protocol's own schema. No network."""
import asyncio
import base64
from datetime import datetime
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

pytest.importorskip("a2a", reason="the official A2A SDK (a2a-sdk) checks protocol conformance")
from a2a.client import ClientConfig, ClientFactory  # noqa: E402
from a2a.utils.errors import TaskNotCancelableError  # noqa: E402
from a2a.types import (AgentCard, CancelTaskRequest, GetTaskRequest, ListTasksRequest, Message, Part,  # noqa: E402
                       Role, SendMessageRequest, Task, TaskState)
from google.protobuf import json_format  # noqa: E402

from tests.helpers import PAN, FakeLLM  # noqa: E402
from vrm.channels.a2a import A2AServer  # noqa: E402
from vrm.channels.bot_api import AgentChannel  # noqa: E402
from vrm.channels.dispatch import Dispatcher  # noqa: E402
from vrm.core import links  # noqa: E402
from vrm.core.config import load_config  # noqa: E402
from vrm.core.engine import Engine  # noqa: E402
from vrm.core.store import Store  # noqa: E402

SECRET, KEY, OTHER = "link-secret", "a2a-key-0123456789abcdef", "other-key-0123456789abcdef"
BASE = "http://testserver"
RM = "tg:9999"


def run(coro):
    return asyncio.run(coro)


def strict(data: dict, message):
    """Parse JSON with the protocol's own schema; unknown or misnamed fields fail."""
    return json_format.ParseDict(data, message)


class Recorder:
    prefix = "tg"

    def __init__(self):
        self.sent = []

    async def send(self, local_id, msg, *, to_rm):
        self.sent.append((f"tg:{local_id}", msg.text))


@pytest.fixture
def a():
    cfg = load_config("config/sbi_securities_poc.yaml")
    cfg.products["sample_personal_loan"].form_mode = "page"
    now = SimpleNamespace(t=datetime(2026, 12, 1, 11, 0, tzinfo=ZoneInfo("Asia/Kolkata")))
    llm = FakeLLM()
    eng = Engine(cfg, Store(":memory:"), llm, clock=lambda: now.t)
    disp, rec = Dispatcher([RM], route=eng.reach), Recorder()
    disp.register(rec)
    channel = AgentChannel(eng, disp, SECRET, {"assistant": KEY, "other": OTHER}, per_minute=50)
    disp.register(channel)
    app = FastAPI()
    app.include_router(A2AServer(channel, base_url=BASE).router)
    case = eng.create_linked_case("LEAD-1", "sample_personal_loan", "Ravi Kumar Sharma",
                                  {"employment_type": "salaried"}, application_no="SBI-LN-2026-0042")
    return SimpleNamespace(eng=eng, llm=llm, app=app, case=case, rec=rec, channel=channel,
                           link=f"https://vrm.example.in/chat?t={links.case_token(SECRET, case)}")


def rpc(a, method, params=None, key=KEY, headers=None):
    h = {"A2A-Version": "1.0"} | ({"Authorization": f"Bearer {key}"} if key else {}) | (headers or {})
    return TestClient(a.app).post("/a2a/v1", headers=h, json={"jsonrpc": "2.0", "id": 7, "method": method,
                                                               "params": params or {}})


def msg(*parts, task_id=None, context_id=None, mid="m1", metadata=None):
    m = {"messageId": mid, "role": "ROLE_USER", "parts": list(parts)}
    if task_id:
        m["taskId"] = task_id
    if context_id:
        m["contextId"] = context_id
    if metadata:
        m["metadata"] = metadata
    return {"message": m}


def open_task(a):
    r = rpc(a, "SendMessage", msg({"text": f"Please help with my loan documents: {a.link}"})).json()
    return r["result"]["task"]


# ---------------------------------------------------------------- the Agent Card
def test_the_agent_card_is_a_valid_a2a_1_0_card():
    from a2a.client.card_resolver import parse_agent_card
    cfg = load_config("config/sbi_securities_poc.yaml")
    eng = Engine(cfg, Store(":memory:"), FakeLLM())
    app = FastAPI()
    app.include_router(A2AServer(AgentChannel(eng, Dispatcher(), SECRET, {"assistant": KEY}), base_url=BASE).router)
    r = TestClient(app).get("/.well-known/agent-card.json")
    assert r.status_code == 200 and r.headers["etag"] and "max-age" in r.headers["cache-control"]
    card = strict(r.json(), AgentCard())
    assert card.name == "SBI Securities Virtual RM"
    assert [(i.url, i.protocol_binding, i.protocol_version) for i in card.supported_interfaces] == [
        (f"{BASE}/a2a/v1", "JSONRPC", "1.0")]
    assert card.security_schemes["agentKey"].http_auth_security_scheme.scheme == "Bearer"
    assert list(card.security_requirements[0].schemes) == ["agentKey"]
    assert not card.capabilities.streaming and not card.capabilities.push_notifications
    assert {s.id for s in card.skills} == {"collect-loan-documents", "answer-document-questions", "application-status"}
    assert parse_agent_card(r.json()).name == card.name  # the SDK's own resolver accepts it


# ---------------------------------------------------------------- the official client, end to end
def test_the_official_a2a_client_holds_the_whole_conversation(a):
    async def scenario():
        http = httpx.AsyncClient(transport=httpx.ASGITransport(app=a.app), base_url=BASE,
                                 headers={"Authorization": f"Bearer {KEY}"})
        client = await ClientFactory(ClientConfig(streaming=False, httpx_client=http)).create_from_url(BASE)

        async def send(text, task=None):
            m = Message(role=Role.ROLE_USER, message_id=f"m-{text[:8]}", parts=[Part(text=text)])
            if task:
                m.task_id, m.context_id = task.id, task.context_id
            return [r async for r in client.send_message(SendMessageRequest(message=m))][-1].task

        task = await send(f"Here is my application link: {a.link}")
        assert task.context_id == a.case.urid and task.status.state == TaskState.TASK_STATE_INPUT_REQUIRED
        assert task.status.message.parts[0].text.startswith("Hi Ravi")  # the welcome, not a re-asked question
        options = json_format.MessageToDict(task.status.message)["parts"][-1]["data"]["options"]
        assert {o["value"] for o in options} == {"consent:yes", "consent:no"}
        task = await send("I agree", task)
        task = await send("Ravi Kumar Sharma", task)
        assert "PAN card" in task.status.message.parts[0].text
        task = await send("Why do you need my PAN?", task)
        assert "KYC" in task.status.message.parts[0].text
        status = json_format.MessageToDict(task.artifacts[0].parts[0].data)
        assert status["urid"] == a.case.urid and status["applicationNo"] == "SBI-LN-2026-0042"

        got = await client.get_task(GetTaskRequest(id=task.id, history_length=4))
        assert len(got.history) == 4 and got.history[-1].role == Role.ROLE_AGENT
        listed = await client.list_tasks(ListTasksRequest())
        assert [t.id for t in listed.tasks] == [task.id] and listed.total_size == 1
        with pytest.raises(TaskNotCancelableError):  # our -32002 arrives as the SDK's own typed error
            await client.cancel_task(CancelTaskRequest(id=task.id))
        await http.aclose()

    run(scenario())
    history = [r["text"] for r in a.eng.store.timeline(f"ag:assistant:{a.case.urid}") if r["kind"] == "bot"]
    assert "Why do you need my PAN?" in history  # one history, marked as written through a bot


# ---------------------------------------------------------------- the wire format, strictly
def test_every_response_is_valid_a2a_json(a):
    task = open_task(a)
    strict(task, Task())
    assert task["id"] == f"task-{a.case.urid}" and task["contextId"] == a.case.urid
    assert task["status"]["state"] == "TASK_STATE_INPUT_REQUIRED" and task["status"]["timestamp"].endswith("Z")
    assert all(m["role"] in ("ROLE_USER", "ROLE_AGENT") for m in task["history"])
    consent = rpc(a, "SendMessage", msg({"data": {"choice": "consent:yes"}}, task_id=task["id"],
                                        context_id=task["contextId"])).json()["result"]["task"]
    strict(consent, Task())
    assert "full name" in consent["status"]["message"]["parts"][0]["text"]
    got = rpc(a, "GetTask", {"id": task["id"], "historyLength": 0}).json()["result"]
    assert len(strict(got, Task()).history) == 0 and "history" not in got


def test_documents_are_sent_inline_and_checked(a):
    task = open_task(a)
    for text in ("I agree", "Ravi Kumar Sharma"):
        rpc(a, "SendMessage", msg({"text": text}, task_id=task["id"]))
    a.llm.docs.append(PAN)
    raw = base64.b64encode(b"pan-image").decode()
    out = rpc(a, "SendMessage", msg({"raw": raw, "filename": "pan.jpg", "mediaType": "image/jpeg"},
                                    task_id=task["id"])).json()["result"]["task"]
    assert "PAN card" in out["status"]["message"]["parts"][0]["text"]
    docs = out["artifacts"][0]["parts"][0]["data"]["progress"]["documents"]
    assert docs[0]["name"] == "PAN card" and docs[0]["status"] == "received"
    bad = rpc(a, "SendMessage", msg({"raw": raw, "mediaType": "text/plain"}, task_id=task["id"])).json()
    assert bad["error"]["code"] == -32005
    url = rpc(a, "SendMessage", msg({"url": "https://example.com/pan.jpg"}, task_id=task["id"])).json()
    assert url["error"]["code"] == -32005  # the server does not fetch addresses it is handed


def test_the_token_can_come_in_metadata_and_a_message_without_one_gets_a_hint(a):
    hint = rpc(a, "SendMessage", msg({"text": "hello"})).json()["result"]
    assert "message" in hint and "chat link" in hint["message"]["parts"][0]["text"]
    strict(hint["message"], Message())
    token = links.case_token(SECRET, a.case)
    task = rpc(a, "SendMessage", msg({"text": "I agree"}, metadata={"applicationToken": token})).json()["result"]["task"]
    assert "full name" in task["status"]["message"]["parts"][0]["text"]  # opened, then the consent answer was handled


# ---------------------------------------------------------------- errors and access
def test_access_and_protocol_errors(a):
    task = open_task(a)
    assert rpc(a, "GetTask", {"id": task["id"]}, key=None).status_code == 401
    assert rpc(a, "GetTask", {"id": task["id"]}, key="wrong-key-0123456789").status_code == 401
    other = rpc(a, "GetTask", {"id": task["id"]}, key=OTHER).json()  # another agent without the token
    assert other["error"]["code"] == -32001 and other["error"]["data"][0]["reason"] == "TASK_NOT_FOUND"
    assert rpc(a, "SendMessage", msg({"text": "hi"}, context_id="VRM000000-AAAAAA")).json()["error"]["code"] == -32602
    mismatch = rpc(a, "SendMessage", msg({"text": "hi"}, task_id=task["id"], context_id="VRM000000-AAAAAA")).json()
    assert mismatch["error"]["code"] == -32602
    assert rpc(a, "CancelTask", {"id": task["id"]}).json()["error"]["code"] == -32002
    assert rpc(a, "SendStreamingMessage", msg({"text": "hi"})).json()["error"]["code"] == -32004
    assert rpc(a, "SubscribeToTask", {"id": task["id"]}).json()["error"]["code"] == -32004
    assert rpc(a, "CreateTaskPushNotificationConfig", {}).json()["error"]["code"] == -32003
    assert rpc(a, "GetExtendedAgentCard", {}).json()["error"]["code"] == -32004
    assert rpc(a, "Nope", {}).json()["error"]["code"] == -32601
    assert rpc(a, "GetTask", {"id": task["id"]}, headers={"A2A-Version": "0.3"}).json()["error"]["code"] == -32009
    c = TestClient(a.app)
    assert c.post("/a2a/v1", content=b"{not json", headers={"Authorization": f"Bearer {KEY}"}).json()["error"]["code"] \
        == -32700
    assert c.post("/a2a/v1", json=[{"jsonrpc": "2.0"}], headers={"Authorization": f"Bearer {KEY}"}).json()["error"][
        "code"] == -32600
    legacy = c.post("/a2a/v1", headers={"Authorization": f"Bearer {KEY}"},
                    json={"jsonrpc": "2.0", "id": 1, "method": "message/send", "params": {}}).json()
    assert legacy["error"]["code"] == -32009  # 0.3 method names: this agent speaks 1.0


def test_a_finished_application_takes_questions_as_messages_not_task_updates(a):
    task = open_task(a)
    a.eng.store.update_case(f"ag:assistant:{a.case.urid}", stage="delivered")
    done = rpc(a, "GetTask", {"id": task["id"]}).json()["result"]
    assert done["status"]["state"] == "TASK_STATE_COMPLETED"
    refused = rpc(a, "SendMessage", msg({"text": "Thanks!"}, task_id=task["id"])).json()
    assert refused["error"]["code"] == -32004
    answer = rpc(a, "SendMessage", msg({"text": "Why do you need my PAN?"}, context_id=a.case.urid)).json()["result"]
    assert "message" in answer and strict(answer["message"], Message())


def test_the_rm_taking_over_shows_in_the_task_and_bot_loops_are_stopped(a):
    task = open_task(a)
    for text in ("I agree", "Ravi Kumar Sharma"):
        rpc(a, "SendMessage", msg({"text": text}, task_id=task["id"]))
    a.eng.take_over(f"ag:assistant:{a.case.urid}", "Asha")
    live = rpc(a, "SendMessage", msg({"text": "Is a scan fine?"}, task_id=task["id"])).json()["result"]["task"]
    assert live["metadata"] == {"withPerson": "Asha"} and live["status"]["state"] == "TASK_STATE_INPUT_REQUIRED"
    assert a.rec.sent[-1] == (RM, "Ravi Kumar Sharma (live chat with Asha): Is a scan fine?")
    a.eng.hand_back(f"ag:assistant:{a.case.urid}", "Asha")
    codes = [rpc(a, "SendMessage", msg({"text": "hello?"}, task_id=task["id"])).json() for _ in range(3)]
    assert "result" in codes[0] and "result" in codes[1]
    assert codes[2]["error"]["code"] == -32000 and codes[2]["error"]["data"][0]["reason"] == "RATE_LIMITED"
