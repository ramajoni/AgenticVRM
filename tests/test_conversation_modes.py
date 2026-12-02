"""Who can talk to whom: customer to bot, bot to customer and RM (with a handoff brief), RM to customer directly
(the RM takes over and the Virtual RM pauses), and bot to bot (another bot speaks for the customer) - no network."""
import asyncio
from datetime import datetime, timedelta
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from tests.helpers import PAN, FakeLLM
from vrm.channels.bot_api import AgentChannel, parse_keys
from vrm.channels.dispatch import Dispatcher
from vrm.channels.webchat import conversation_state
from vrm.console import api as console_api
from vrm.console.accounts import Accounts
from vrm.core import links
from vrm.core.config import load_config
from vrm.core.engine import Engine
from vrm.core.store import Store

IST = ZoneInfo("Asia/Kolkata")
SECRET, CONSOLE_KEY = "link-secret", "console-key"
BOT_KEY, OTHER_KEY = "bot-key-0123456789abcdef", "other-key-0123456789abcdef"
CHAT, RM = "tg:1001", "tg:9999"
H = {"X-Console": "1"}


def run(coro):
    return asyncio.run(coro)


class Recorder:
    prefix = "tg"

    def __init__(self):
        self.sent = []

    async def send(self, local_id, msg, *, to_rm):
        self.sent.append((f"tg:{local_id}", msg.text, to_rm))

    def to(self, address):
        return [t for a, t, _ in self.sent if a == address]


@pytest.fixture
def m():
    cfg = load_config("config/sbi_securities_poc.yaml")
    cfg.products["sample_personal_loan"].form_mode = "page"
    now = SimpleNamespace(t=datetime(2026, 12, 1, 11, 0, tzinfo=IST))
    llm = FakeLLM()
    eng = Engine(cfg, Store(":memory:"), llm, clock=lambda: now.t)
    disp, rec = Dispatcher([RM], route=eng.reach), Recorder()
    disp.register(rec)
    bots = AgentChannel(eng, disp, SECRET, {"sbi-app": BOT_KEY, "partner-bot": OTHER_KEY}, per_minute=50)
    disp.register(bots)
    accounts = Accounts(eng.store, "session-secret", CONSOLE_KEY)
    app = FastAPI()
    app.include_router(accounts.router)
    app.include_router(console_api.make_router(eng, disp, None, CONSOLE_KEY, accounts=accounts))
    app.include_router(bots.router)
    console = TestClient(app)
    r = console.post("/api/session/setup", headers=H, json={"console_key": CONSOLE_KEY, "username": "asha",
                                                             "name": "Asha", "password": "correct horse 42"})
    assert r.status_code == 200, r.text
    return SimpleNamespace(eng=eng, llm=llm, now=now, rec=rec, disp=disp, bots=bots, console=console,
                           app=app, cfg=cfg)


def collecting(m, address=CHAT):
    """A salaried applicant's case, opened on Telegram, consent given, name given: collecting documents."""
    case = m.eng.create_linked_case("LEAD-1", "sample_personal_loan", "Ravi Kumar Sharma",
                                    {"employment_type": "salaried"}, application_no="SBI-LN-2026-0042")
    m.eng.bind(case.urid, address, "Ravi")
    run(m.eng.on_choice(address, "consent:yes"))
    run(m.eng.on_text(address, "Ravi Kumar Sharma"))
    return m.eng.store.get_case(address)


def say(m, text, address=CHAT):
    run(m.disp.deliver(run(m.eng.on_text(address, text))))


# ---------------------------------------------------------------- human to bot
def test_customer_to_bot(m):
    collecting(m)
    say(m, "Why do you need my PAN?")
    assert "KYC" in m.rec.to(CHAT)[-1]


# ---------------------------------------------------------------- human to human
def test_the_rm_takes_over_and_the_virtual_rm_pauses_until_handed_back(m):
    collecting(m)
    assert m.console.post(f"/api/cases/{CHAT}/takeover", headers=H).json()["live_with"] == "Asha"
    assert m.rec.to(CHAT)[-1] == "Asha from SBI Securities has joined this chat. You're talking with a person now."
    assert conversation_state(m.eng, CHAT, 0)["with_person"] == "Asha"  # the web chat header says so

    replies = len(m.rec.to(CHAT))
    say(m, "Can I send the salary slip tomorrow?")
    assert len(m.rec.to(CHAT)) == replies  # the Virtual RM does not answer
    assert m.rec.to(RM)[-1] == "Ravi Kumar Sharma (live chat with Asha): Can I send the salary slip tomorrow?"
    m.console.post(f"/api/cases/{CHAT}/message", headers=H, json={"text": "Yes, tomorrow is fine."})
    assert m.rec.to(CHAT)[-1] == "Asha: Yes, tomorrow is fine."

    m.now.t += timedelta(hours=5)
    assert [o for o in run(m.eng.due_nudges()) if o.to == "customer"] == []  # no reminders during a live chat
    m.llm.docs.append(PAN)
    run(m.disp.deliver(run(m.eng.on_file(CHAT, b"pan", "image/jpeg"))))
    assert "PAN card" in m.rec.to(CHAT)[-1]  # documents are still checked

    m.console.post(f"/api/cases/{CHAT}/handback", headers=H)
    back = m.rec.to(CHAT)[-1]
    assert back.startswith("Asha has handed you back to me, the Virtual RM.") and "Latest salary slip" in back
    say(m, "Why do you need my PAN?")
    assert "KYC" in m.rec.to(CHAT)[-1]  # the Virtual RM answers again
    kinds = [r["kind"] for r in m.eng.store.timeline(CHAT) if r["direction"] == "system"]
    assert "takeover" in kinds and "handback" in kinds


def test_stop_still_works_during_a_live_chat_and_a_colleague_can_take_over(m):
    collecting(m)
    m.eng.take_over(CHAT, "Asha")
    m.eng.take_over(CHAT, "Vikram")
    assert m.eng.store.get_case(CHAT).rm_handler == "Vikram"
    assert any("Vikram took over the conversation from Asha" in r["text"] for r in m.eng.store.timeline(CHAT))
    say(m, "STOP")
    assert m.eng.store.get_case(CHAT).opted_out_at
    assert m.console.post(f"/api/cases/{CHAT}/takeover", headers=H).status_code == 409


def test_handing_back_an_escalated_case_returns_it_to_collecting(m):
    collecting(m)
    say(m, "I don't have a salary slip")  # escalated: needs the RM
    assert m.eng.store.get_case(CHAT).stage == "needs_rm"
    m.eng.take_over(CHAT, "Asha")
    m.eng.hand_back(CHAT, "Asha")
    case = m.eng.store.get_case(CHAT)
    assert case.stage == "collecting" and case.rm_reasons  # the point to review stays for the end


# ---------------------------------------------------------------- bot to human
def test_a_handoff_to_the_rm_carries_a_brief(m):
    collecting(m)
    say(m, "I don't have a salary slip")
    alert = m.rec.to(RM)[-1]
    assert alert.startswith("Needs you: Ravi Kumar Sharma - Customer says they cannot provide the salary slip")
    assert "Ravi Kumar Sharma · Sample Personal Loan · SBI-LN-2026-0042" in alert
    assert "Documents: 0 of 3 in. Still needed: PAN card, Latest salary slip, Bank statement, last 3 months." in alert
    assert 'Last from the customer (on Telegram): "I don\'t have a salary slip"' in alert
    detail = m.console.get(f"/api/cases/{CHAT}", headers=H).json()
    assert "To review: Customer says they cannot provide the salary slip" in detail["brief"]


# ---------------------------------------------------------------- bot to bot
def bot(m, key=BOT_KEY):
    c = TestClient(m.app)
    c.headers.update({"Authorization": f"Bearer {key}"})
    return c


def test_a_bot_speaks_for_the_customer_in_the_same_conversation(m):
    case = collecting(m)
    token = links.case_token(SECRET, case)
    assert TestClient(m.app).post("/agents/v1/conversations", json={"token": token}).status_code == 401
    b = bot(m)
    opened = b.post("/agents/v1/conversations", json={"token": token}).json()
    conv = opened["conversation_id"]
    assert conv == case.urid and "Welcome back, Ravi" in opened["messages"][-2]["text"]

    out = b.post(f"/agents/v1/conversations/{conv}/messages", json={"text": "Why do you need my PAN?"}).json()
    assert [(x["from"], x["kind"]) for x in out["messages"]] == [("customer", "bot"), ("agent", "text")]
    assert "KYC" in out["messages"][-1]["text"]
    timeline = m.eng.store.timeline(CHAT)  # one history: Telegram and the bot
    assert any(r["kind"] == "bot" and r["text"] == "Why do you need my PAN?" for r in timeline)
    assert any("sbi-app (a bot) joined the conversation" in r["text"] for r in timeline)

    m.llm.docs.append(PAN)
    doc = b.post(f"/agents/v1/conversations/{conv}/documents?filename=pan.jpg", content=b"pan",
                 headers={"Content-Type": "image/jpeg"}).json()
    assert "PAN card" in doc["messages"][-1]["text"]
    assert b.post(f"/agents/v1/conversations/{conv}/documents", content=b"x",
                  headers={"Content-Type": "text/plain"}).status_code == 415

    other = bot(m, OTHER_KEY)  # another bot without the token cannot read it
    assert other.get(f"/agents/v1/conversations/{conv}/messages").status_code == 404


def test_the_rm_can_take_over_a_bot_conversation(m):
    case = collecting(m)
    b = bot(m)
    conv = b.post("/agents/v1/conversations", json={"token": links.case_token(SECRET, case)}).json()["conversation_id"]
    m.console.post(f"/api/cases/{CHAT}/takeover", headers=H)
    out = b.post(f"/agents/v1/conversations/{conv}/messages", json={"text": "Is a scanned copy fine?"}).json()
    assert out["with_person"] == "Asha" and [x["from"] for x in out["messages"]] == ["customer"]
    assert m.rec.to(RM)[-1].endswith("(live chat with Asha): Is a scanned copy fine?")
    last = out["last_id"]
    m.console.post(f"/api/cases/{CHAT}/message", headers=H, json={"text": "Yes, a clear scan works."})
    new = b.get(f"/agents/v1/conversations/{conv}/messages?after={last}").json()["messages"]
    assert [(x["from"], x["text"]) for x in new] == [("rm", "Asha: Yes, a clear scan works.")]


def test_a_bot_can_open_a_new_application_and_its_consent_is_recorded_as_given_through_a_bot(m):
    case = m.eng.create_linked_case("LEAD-9", "sample_personal_loan", "Neha Rao", {"employment_type": "salaried"})
    b = bot(m)
    opened = b.post("/agents/v1/conversations", json={"token": links.case_token(SECRET, case)}).json()
    assert {o["value"] for o in opened["options"]} == {"consent:yes", "consent:no"}
    out = b.post(f"/agents/v1/conversations/{case.urid}/choices", json={"value": "consent:yes"}).json()
    assert "full name" in out["messages"][-1]["text"]
    rows = m.eng.store.timeline(f"ag:sbi-app:{case.urid}")
    assert any("sbi-app (a bot) answered the consent question for the customer: I agree" in r["text"] for r in rows)
    assert b.post(f"/agents/v1/conversations/{case.urid}/choices", json={"value": "consent:yes"}).status_code == 409


def test_bots_cannot_talk_in_circles(m):
    case = collecting(m)
    b = bot(m)
    conv = b.post("/agents/v1/conversations", json={"token": links.case_token(SECRET, case)}).json()["conversation_id"]
    url = f"/agents/v1/conversations/{conv}/messages"
    last_vrm = [r["text"] for r in m.eng.store.timeline(CHAT) if r["direction"] == "out"][-1]
    assert b.post(url, json={"text": last_vrm}).status_code == 409  # an echo of the Virtual RM is ignored
    assert b.post(url, json={"text": "hello?"}).status_code == 200
    assert b.post(url, json={"text": "Hello?"}).status_code == 200
    third = b.post(url, json={"text": "hello? "})
    assert third.status_code == 429 and "RM has been asked" in third.json()["detail"]
    assert "sent the same message 3 times" in m.rec.to(RM)[-1]
    assert m.eng.store.get_case(CHAT).stage == "needs_rm"


def test_a_bot_is_limited_to_a_number_of_messages_a_minute(m):
    case = collecting(m)
    clock = SimpleNamespace(t=0.0)
    bots = AgentChannel(m.eng, m.disp, SECRET, {"sbi-app": BOT_KEY}, per_minute=3, clock=lambda: clock.t)
    app = FastAPI()
    app.include_router(bots.router)
    b = TestClient(app, headers={"Authorization": f"Bearer {BOT_KEY}"})
    conv = b.post("/agents/v1/conversations", json={"token": links.case_token(SECRET, case)}).json()["conversation_id"]
    codes = [b.post(f"/agents/v1/conversations/{conv}/messages", json={"text": f"question {i}?"}).status_code
             for i in range(4)]
    assert codes == [200, 200, 200, 429]
    clock.t += 61
    assert b.post(f"/agents/v1/conversations/{conv}/messages", json={"text": "question 5?"}).status_code == 200


def test_agent_keys_and_the_documented_api():
    assert parse_keys("sbi-app:" + BOT_KEY + ", Bad Name:x, short:abc") == {"sbi-app": BOT_KEY}
    eng = Engine(load_config("config/sbi_securities_poc.yaml"), Store(":memory:"), FakeLLM())
    app = FastAPI()
    app.include_router(AgentChannel(eng, Dispatcher(), SECRET, {"sbi-app": BOT_KEY}).router)
    spec = app.openapi()
    assert spec["components"]["securitySchemes"]["AgentKey"]["scheme"] == "bearer"
    say_op = spec["paths"]["/agents/v1/conversations/{conversation_id}/messages"]["post"]
    assert say_op["tags"] == ["Agents (bot to bot)"] and {"409", "429"} <= set(say_op["responses"])
