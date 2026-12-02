"""Web chat channel (ChatGPT-style page): text, voice and files as input - no network."""
from datetime import datetime
from zoneinfo import ZoneInfo

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from tests.helpers import PAN, FakeLLM, FakeMail
from vrm.channels.dispatch import Dispatcher
from vrm.channels.speech import SpeechUnavailable
from vrm.channels.webchat import WebChatChannel
from vrm.core import links
from vrm.core.config import load_config
from vrm.core.engine import Engine
from vrm.core.store import Store

SECRET = "chat-secret"
H = {"X-VRM-Chat": "1"}
WAV = b"RIFF" + b"\0" * 40  # content does not matter to the fake speech service


class FakeSpeech:
    def __init__(self, transcript="Ravi Kumar Sharma", fail=None):
        self.transcript, self.fail, self.calls = transcript, fail, []

    async def transcribe(self, audio, media_type, language):
        self.calls.append((len(audio), media_type, language))
        if self.fail:
            raise SpeechUnavailable(self.fail)
        return self.transcript, "hi-IN"

    async def speak(self, text, language):
        self.calls.append(("speak", text, language))
        if self.fail:
            raise SpeechUnavailable(self.fail)
        return b"ID3-mp3"


def make(speech=None, form_mode="page"):
    cfg = load_config("config/sbi_securities_poc.yaml")
    cfg.products["sample_personal_loan"].form_mode = form_mode
    now = datetime(2026, 8, 15, 11, 0, tzinfo=ZoneInfo("Asia/Kolkata"))
    llm = FakeLLM()
    eng = Engine(cfg, Store(":memory:"), llm, clock=lambda: now)
    disp = Dispatcher()
    chat = WebChatChannel(eng, disp, SECRET, speech=speech)
    disp.register(chat)
    app = FastAPI()
    app.include_router(chat.router)
    app.state.chat = chat
    return TestClient(app), eng, llm


def linked_case(eng, profile=None):
    case = eng.create_linked_case("LEAD-7", "sample_personal_loan", "Ravi Kumar Sharma", profile or {})
    return case, links.make_bind_token(SECRET, case.urid)


def texts(state):
    return [m["text"] for m in state["messages"]]


def test_page_and_session_guards():
    client, eng, _ = make()
    assert "<title>Virtual RM</title>" in client.get("/chat").text
    assert client.post("/chat/api/session", json={}).status_code == 400  # no X-VRM-Chat header
    assert client.get("/chat/api/messages", headers=H).status_code == 401  # no session cookie
    client.cookies.set("vrm_chat", "abc.forged", path="/chat")
    assert client.get("/chat/api/messages", headers=H).status_code == 401
    assert client.post("/chat/api/session", json={"token": "VRM000000-AAAAAA_1_0123456789abcdef"},
                       headers=H).status_code == 400  # forged link


def test_link_opens_case_and_text_conversation_runs():
    client, eng, llm = make()
    case, token = linked_case(eng)
    s = client.post("/chat/api/session", json={"token": token}, headers=H).json()
    assert s["case"]["urid"] == case.urid and "Before we start" in texts(s)[1]
    assert [o["value"] for o in s["options"]] == ["consent:yes", "consent:no"]
    assert eng.store.get_case_by_urid(case.urid).channel == "wc"
    s = client.post("/chat/api/choice", json={"value": "consent:yes"}, headers=H).json()
    assert texts(s)[-1].startswith("To begin, please reply with your full name")
    s = client.post("/chat/api/text", json={"text": "Ravi Kumar Sharma"}, headers=H).json()
    assert texts(s)[0] == "Ravi Kumar Sharma" and texts(s)[-1].endswith("Are you salaried or self-employed?")
    assert [o["label"] for o in s["options"]] == ["Salaried", "Self-employed"] and not s["accepts_files"]
    s = client.post("/chat/api/choice", json={"value": "salaried"}, headers=H).json()
    assert texts(s)[0] == "Salaried" and "Latest salary slip" in texts(s)[-1] and s["accepts_files"]
    assert client.post("/chat/api/choice", json={"value": "salaried"}, headers=H).status_code == 409  # stale button
    # reopening the page resumes the same conversation
    again = client.post("/chat/api/session", json={}, headers=H).json()
    assert again["case"]["urid"] == case.urid and len(again["messages"]) >= 6


def test_files_are_checked_and_wrong_types_refused():
    client, eng, llm = make()
    _, token = linked_case(eng, {"employment_type": "salaried"})
    client.post("/chat/api/session", json={"token": token}, headers=H)
    client.post("/chat/api/choice", json={"value": "consent:yes"}, headers=H)
    client.post("/chat/api/text", json={"text": "Ravi Kumar Sharma"}, headers=H)
    r = client.post("/chat/api/file?filename=notes.txt", content=b"hi", headers=H | {"Content-Type": "text/plain"})
    assert r.status_code == 415
    llm.docs = [PAN]
    s = client.post("/chat/api/file?filename=pan.jpg", content=b"\xff\xd8img",
                    headers=H | {"Content-Type": "image/jpeg"}).json()
    assert s["messages"][0]["kind"] == "file" and "Got your PAN card" in texts(s)[-1]


def test_voice_note_is_transcribed_and_marked_as_voice():
    speech = FakeSpeech()
    client, eng, _ = make(speech)
    _, token = linked_case(eng)
    client.post("/chat/api/session", json={"token": token}, headers=H)
    client.post("/chat/api/choice", json={"value": "consent:yes"}, headers=H)
    assert client.post("/chat/api/voice", content=b"x", headers=H | {"Content-Type": "audio/webm"}).status_code == 415
    s = client.post("/chat/api/voice?lang=hi-IN", content=WAV, headers=H | {"Content-Type": "audio/wav"}).json()
    assert speech.calls == [(len(WAV), "audio/wav", "hi-IN")]
    assert s["messages"][0] == s["messages"][0] | {"from": "customer", "kind": "voice", "text": "Ravi Kumar Sharma"}
    assert s["language"] == "hi-IN"  # the page switches its voice language to what the customer spoke
    assert eng.store.get_case_by_urid(_case_urid(eng)).full_name == "Ravi Kumar Sharma"  # handled like typed text


def _case_urid(eng):
    return eng.store.all_cases()[0].urid


@pytest.mark.parametrize("speech,code,words", [(None, 503, "not switched on"),
                                               (FakeSpeech(fail="Voice notes are not available right now."), 503,
                                                "not available")])
def test_voice_off_or_unavailable_says_so(speech, code, words):
    client, eng, _ = make(speech)
    client.post("/chat/api/session", json={}, headers=H)
    r = client.post("/chat/api/voice", content=WAV, headers=H | {"Content-Type": "audio/wav"})
    assert r.status_code == code and words in r.json()["detail"]


def test_same_link_opens_the_same_chat_in_another_browser_and_rm_replies_arrive_by_polling():
    first, eng, _ = make()
    case, token = linked_case(eng)
    first.post("/chat/api/session", json={"token": token}, headers=H)
    first.post("/chat/api/choice", json={"value": "consent:yes"}, headers=H)
    other = TestClient(first.app)  # the customer's laptop, after starting on their phone
    s = other.post("/chat/api/session", json={"token": token}, headers=H).json()
    assert s["case"]["urid"] == case.urid and "notice" not in s
    assert "Before we start" in texts(s)[1] and "I agree" in texts(s)  # the whole history is there
    other.post("/chat/api/text", json={"text": "Ravi Kumar Sharma"}, headers=H)  # and the chat carries on
    cid = eng.store.get_case_by_urid(case.urid).customer_id
    assert eng.store.get_case(cid).full_name == "Ravi Kumar Sharma"
    assert any("another browser" in r["text"] for r in eng.store.timeline(cid) if r["direction"] == "system")
    reopened = other.post("/chat/api/session", json={"token": token}, headers=H).json()
    assert reopened["case"]["urid"] == case.urid  # reopening is quiet: one log line per new browser
    assert sum("another browser" in r["text"] for r in eng.store.timeline(cid)) == 1
    last = first.get("/chat/api/messages", headers=H).json()["last_id"]
    eng.store.log(cid, "out", "rm", "your relationship manager: I'll call you at 4pm.", eng.clock())
    s = first.get(f"/chat/api/messages?after={last}", headers=H).json()
    assert [(m["from"], m["text"]) for m in s["messages"]] == [("rm", "your relationship manager: I'll call you at 4pm.")]


def test_new_visitor_without_a_link_picks_a_product():
    client, eng, _ = make()
    s = client.post("/chat/api/session", json={}, headers=H).json()
    assert "Which product did you apply for?" in texts(s)[0]
    assert [o["value"] for o in s["options"]] == ["sample_personal_loan"]


def test_a_question_instead_of_an_answer_is_answered_then_asked_again():
    client, eng, llm = make()
    _, token = linked_case(eng)
    client.post("/chat/api/session", json={"token": token}, headers=H)
    client.post("/chat/api/choice", json={"value": "consent:yes"}, headers=H)
    client.post("/chat/api/text", json={"text": "Ravi Kumar Sharma"}, headers=H)
    s = client.post("/chat/api/text", json={"text": "What is the interest rate?"}, headers=H).json()
    assert texts(s)[1:] == ["(reply)", "Meanwhile, are you salaried or self-employed?"]  # FakeLLM answers "(reply)"
    assert [o["value"] for o in s["options"]] == ["salaried", "self_employed"]
    assert eng.store.all_cases()[0].profile == {}  # the question was not taken as an answer


def test_agent_replies_can_be_heard_but_only_in_your_own_conversation():
    speech = FakeSpeech()
    client, eng, _ = make(speech)
    _, token = linked_case(eng)
    s = client.post("/chat/api/session", json={"token": token}, headers=H).json()
    agent_msg = s["messages"][0]["id"]
    r = client.get(f"/chat/api/speak?id={agent_msg}&lang=ta-IN", headers=H)
    assert r.status_code == 200 and r.headers["content-type"] == "audio/mpeg" and r.content == b"ID3-mp3"
    assert speech.calls[-1][0] == "speak" and speech.calls[-1][2] == "ta-IN"
    s = client.post("/chat/api/choice", json={"value": "consent:yes"}, headers=H).json()
    mine = next(m["id"] for m in s["messages"] if m["from"] == "customer")
    assert client.get(f"/chat/api/speak?id={mine}", headers=H).status_code == 404  # only agent/RM messages
    stranger = TestClient(client.app)
    stranger.post("/chat/api/session", json={}, headers=H)
    assert stranger.get(f"/chat/api/speak?id={agent_msg}", headers=H).status_code == 404  # not their conversation


def test_spoken_replies_off_without_the_speech_service():
    client, eng, _ = make(None)
    s = client.post("/chat/api/session", json={}, headers=H).json()
    r = client.get(f"/chat/api/speak?id={s['messages'][0]['id']}", headers=H)
    assert r.status_code == 503 and "not switched on" in r.json()["detail"]


def test_web_chat_reminders_and_rm_replies_follow_the_customer_by_email():
    import asyncio
    from vrm.channels.invites import LinkMailer
    from vrm.core.engine import Outbound
    client, eng, _ = make()
    case = eng.create_linked_case("LEAD-8", "sample_personal_loan", "Neha Kulkarni", {}, application_no="SBI-LN-1",
                                  email="neha@example.com")
    client.post("/chat/api/session", json={"token": links.make_bind_token(SECRET, case.urid)}, headers=H)
    cid = eng.store.get_case_by_urid(case.urid).customer_id
    mail = FakeMail()
    chat = client.app.state.chat
    chat.relay = LinkMailer(eng, mail, lambda c: {"web": "https://vrm.example/chat?t=same"}).relay

    def send(text, kind="text"):
        asyncio.run(chat.send(cid[3:], Outbound("customer", text, cid, kind=kind), to_rm=False))

    send("Just a reminder: your PAN card is still pending.", "nudge")
    send("your relationship manager: I'll call you at 4pm.", "rm")
    send("Got your PAN card, thank you.")  # an ordinary reply is only shown in the chat
    assert [(m[1], m[2], m[3]) for m in mail.sent] == [
        ("Reminder: Your SBI Securities loan application SBI-LN-1",
         "Just a reminder: your PAN card is still pending.", "https://vrm.example/chat?t=same"),
        ("New message: Your SBI Securities loan application SBI-LN-1",
         "your relationship manager: I'll call you at 4pm.", "https://vrm.example/chat?t=same")]
    eng.opt_out(cid, eng.clock())
    send("Another reminder.", "nudge")
    assert len(mail.sent) == 2  # STOP means no more emails either


def test_web_chat_shows_an_application_started_on_telegram_and_its_progress():
    import asyncio
    client, eng, llm = make()
    case, token = linked_case(eng)
    eng.bind(case.urid, "tg:77", "Ravi")
    asyncio.run(eng.on_choice("tg:77", "consent:yes"))
    s = client.post("/chat/api/session", json={"token": token}, headers=H).json()
    t = texts(s)
    assert "Before we start" in t[1] and "I agree" in t and any("Welcome back" in x for x in t)
    steps = {x["label"]: x["status"] for x in s["progress"]["steps"]}
    assert steps["Agree to continue"] == "done" and steps["Your details"] == "current" and steps["Documents"] == "todo"
    client.post("/chat/api/text", json={"text": "Ravi Kumar Sharma"}, headers=H)  # answered on the web...
    assert eng.store.get_case("tg:77").full_name == "Ravi Kumar Sharma"  # ...known on Telegram
    client.post("/chat/api/choice", json={"value": "salaried"}, headers=H)
    llm.docs.append(PAN)
    s = client.post("/chat/api/file?filename=pan.jpg", content=b"img", headers=H | {"Content-Type": "image/jpeg"}).json()
    docs = {d["name"]: d["status"] for d in s["progress"]["documents"]}
    assert docs == {"PAN card": "received", "Latest salary slip": "pending", "Bank statement, last 3 months": "pending"}
    assert any(x["label"] == "Documents" and x["detail"] == "1 of 3 received" for x in s["progress"]["steps"])


# ---------------------------------------------------------------- the web chat widget (an iframe on a lender's site)
def test_the_embedded_chat_keeps_its_session_in_a_header_not_a_cookie():
    client, eng, _ = make()
    _, token = linked_case(eng)
    plain = client.post("/chat/api/session", json={"token": token}, headers=H).json()
    assert "session" not in plain  # the plain page relies on its HttpOnly cookie alone

    frame = TestClient(client.app)  # a frame on another site: the browser sends it no cookie
    embedded = frame.post("/chat/api/session", json={"token": token}, headers=H | {"X-VRM-Embed": "1"}).json()
    session = embedded["session"]
    assert texts(embedded)  # the welcome and consent question, in the frame's own conversation
    frame.cookies.clear()
    s = frame.post("/chat/api/choice", json={"value": "consent:yes"}, headers=H | {"X-VRM-Session": session}).json()
    assert any("full name" in t for t in texts(s))
    later = TestClient(client.app).get("/chat/api/messages?after=0", headers=H | {"X-VRM-Session": session})
    assert later.status_code == 200 and texts(later.json()) == texts(frame.get(
        "/chat/api/messages?after=0", headers=H | {"X-VRM-Session": session}).json())
    forged = session[:-1] + ("0" if session[-1] != "0" else "1")
    assert TestClient(client.app).get("/chat/api/messages", headers=H | {"X-VRM-Session": forged}).status_code == 401


def test_only_allowed_sites_may_frame_the_chat_and_the_widget_is_served():
    cfg = load_config("config/sbi_securities_poc.yaml")
    eng = Engine(cfg, Store(":memory:"), FakeLLM())
    chat = WebChatChannel(eng, Dispatcher(), SECRET,
                          widget_origins=["https://www.lender.example", "javascript:alert(1)", "https://portal.lender.example:8443"])
    app = FastAPI()
    app.include_router(chat.router)
    c = TestClient(app)
    assert c.get("/chat").headers["content-security-policy"] == (
        "frame-ancestors 'self' https://www.lender.example https://portal.lender.example:8443")
    js = c.get("/widget.js")
    assert js.status_code == 200 and js.headers["content-type"].startswith("text/javascript")
    assert "/chat?embed=1" in js.text and "window.VirtualRM" in js.text
    assert c.get("/widget/demo").status_code == 200
    default = WebChatChannel(eng, Dispatcher(), SECRET)
    app2 = FastAPI()
    app2.include_router(default.router)
    assert TestClient(app2).get("/chat").headers["content-security-policy"] == "frame-ancestors 'self'"
