"""WhatsApp webhook, email, A2UI forms and knowledge base - no network, stubbed AI."""
import hashlib
import hmac
import json
import os
from datetime import timedelta
from email.message import EmailMessage
from types import SimpleNamespace

import httpx
import pytest

os.environ.update({
    "OPENAI_API_KEY": "test", "VRM_DB": ":memory:", "PUBLIC_BASE_URL": "https://vrm.example",
    "FORM_SECRET": "s3cret", "WHATSAPP_TOKEN": "tok", "WHATSAPP_PHONE_NUMBER_ID": "111",
    "WHATSAPP_VERIFY_TOKEN": "verify-me", "WHATSAPP_APP_SECRET": "app-secret",
    "RM_IDS": "wa:919900000001",
})
os.environ.pop("TELEGRAM_BOT_TOKEN", None)
os.environ.pop("EMAIL_ADDRESS", None)

import server  # noqa: E402  (reads the environment above)
from fastapi.testclient import TestClient  # noqa: E402
from tests.helpers import PAN, FakeLLM  # noqa: E402
from vrm.channels.email import EmailChannel, parse, strip_quoted  # noqa: E402
from vrm.core import forms  # noqa: E402
from vrm.core.knowledge import KnowledgeBase  # noqa: E402
from vrm.core.llm import AgentsLLM  # noqa: E402

CUSTOMER = "919800000002"


@pytest.fixture
def wa():
    """The server app with a stubbed AI and a fake Graph API that records sends."""
    llm = FakeLLM()
    server.rm.engine.llm = llm
    server.rm.engine.store.db.executescript("DELETE FROM cases; DELETE FROM documents; DELETE FROM events;")
    server.rm.whatsapp.seen.clear()
    server.rm.whatsapp.last_inbound.clear()
    sent = []

    def graph(req: httpx.Request):
        if req.method == "POST":
            sent.append(json.loads(req.content))
            return httpx.Response(200, json={"messages": [{"id": "wamid.x"}]})
        if req.url.path.endswith("/media-1"):
            return httpx.Response(200, json={"url": "https://lookaside.example/media-1", "file_size": 3})
        return httpx.Response(200, content=b"img")

    server.rm.whatsapp.http = httpx.AsyncClient(transport=httpx.MockTransport(graph))
    return TestClient(server.app), llm, sent


def post(client, messages, name="Ravi", secret=b"app-secret"):
    body = json.dumps({"entry": [{"changes": [{"value": {
        "contacts": [{"wa_id": m.get("from", CUSTOMER), "profile": {"name": name}} for m in messages],
        "messages": messages}}]}]}).encode()
    sig = "sha256=" + hmac.new(secret, body, hashlib.sha256).hexdigest()
    return client.post("/whatsapp/webhook", content=body,
                       headers={"x-hub-signature-256": sig, "content-type": "application/json"})


def text(body, mid):
    return {"from": CUSTOMER, "id": mid, "type": "text", "text": {"body": body}}


# ---------------------------------------------------------------- WhatsApp
def test_webhook_verification(wa):
    client, _, _ = wa
    ok = client.get("/whatsapp/webhook", params={"hub.mode": "subscribe", "hub.verify_token": "verify-me",
                                                 "hub.challenge": "42"})
    assert ok.status_code == 200 and ok.text == "42"
    assert client.get("/whatsapp/webhook", params={"hub.mode": "subscribe", "hub.verify_token": "x",
                                                   "hub.challenge": "42"}).status_code == 403


def test_bad_signature_rejected(wa):
    client, _, sent = wa
    assert post(client, [text("hi", "m1")], secret=b"wrong").status_code == 401
    assert sent == []


def test_whatsapp_conversation_buttons_upload_and_form_link(wa):
    client, llm, sent = wa
    assert post(client, [text("hi", "m1")]).status_code == 200
    buttons = sent[-1]["interactive"]
    assert buttons["type"] == "button"
    assert [b["reply"]["id"] for b in buttons["action"]["buttons"]] == ["personal_loan", "business_loan"]

    post(client, [{"from": CUSTOMER, "id": "m2", "type": "interactive",
                   "interactive": {"type": "button_reply", "button_reply": {"id": "personal_loan"}}}])
    post(client, [text("Ravi Kumar Sharma", "m3")])
    checklist = sent[-1]["text"]["body"]
    assert "https://vrm.example/forms/" in checklist and "PAN card" in checklist

    llm.docs.append(PAN)
    post(client, [{"from": CUSTOMER, "id": "m4", "type": "image",
                   "image": {"id": "media-1", "mime_type": "image/jpeg"}}])
    assert "checking your document" in sent[-2]["text"]["body"]
    assert "Got your PAN card" in sent[-1]["text"]["body"]


def test_duplicate_webhook_delivery_processed_once(wa):
    client, _, sent = wa
    post(client, [text("hi", "dup")])
    n = len(sent)
    post(client, [text("hi", "dup")])
    assert len(sent) == n


def test_nudge_outside_24h_window_uses_template(wa):
    client, _, sent = wa
    post(client, [text("hi", "m1")])
    eng = server.rm.engine
    cid = f"wa:{CUSTOMER}"
    eng.store.update_case(cid, state="collecting", stage="collecting", product_id="personal_loan",
                          full_name="Ravi Kumar Sharma")
    old = eng.clock() - timedelta(hours=30)
    eng.store.update_case(cid, last_customer_at=old)
    server.rm.whatsapp.last_inbound[CUSTOMER] = old
    eng.cfg.nudge.allowed_hours = (0, 24)
    import asyncio
    asyncio.run(server.rm.dispatcher.deliver(asyncio.run(eng.due_nudges())))
    tpl = sent[-1]
    assert tpl["type"] == "template" and tpl["template"]["name"] == "vrm_document_reminder"
    params = [p["text"] for p in tpl["template"]["components"][0]["parameters"]]
    assert params[0] == "Ravi" and "PAN card" in params[1] and "\n" not in params[1]


def test_rm_command_over_whatsapp(wa):
    client, _, sent = wa
    post(client, [{"from": "919900000001", "id": "r1", "type": "text", "text": {"body": "briefing"}}])
    assert sent[-1]["to"] == "919900000001" and "Good morning" in sent[-1]["text"]["body"]


# ---------------------------------------------------------------- A2UI forms
def start_case(client):
    post(client, [text("hi", "f1")])
    post(client, [{"from": CUSTOMER, "id": "f2", "type": "interactive",
                   "interactive": {"type": "button_reply", "button_reply": {"id": "personal_loan"}}}])
    post(client, [text("Ravi Kumar Sharma", "f3")])
    return forms.make_token("s3cret", f"wa:{CUSTOMER}")


def jsonl(r):
    return [json.loads(line) for line in r.text.splitlines() if line]


def valid_context():
    return {"full_name": "Ravi Kumar Sharma", "date_of_birth": "1990-04-12", "pan_number": "abcde1234f",
            "email": "ravi@example.com", "employer_name": "Acme", "monthly_income": "62,000",
            "loan_amount": "300000", "tenure_months": ["36"], "current_address": "Bengaluru", "consent": True}


def action(context):
    return {"version": "1.0", "action": {"name": "submit_application", "surfaceId": "application_form",
                                         "sourceComponentId": "submit", "timestamp": "2026-11-27T10:00:00Z",
                                         "context": context}}


def test_form_is_generated_from_config_as_a2ui_v1(wa):
    client, _, _ = wa
    token = start_case(client)
    assert client.get(f"/forms/{token}").status_code == 200
    msgs = jsonl(client.get(f"/forms/{token}/a2ui"))
    create = msgs[0]["createSurface"]
    assert msgs[0]["version"] == "1.0" and create["surfaceId"] == "application_form"
    comps = {c["id"]: c for c in create["components"]}
    assert "root" in comps and comps["submit"]["action"]["event"]["name"] == "submit_application"
    assert comps["field_pan_number"]["component"] == "TextField"
    assert any(ch["condition"].get("@call") == "regex" for ch in comps["field_pan_number"]["@checks"])
    assert comps["field_tenure_months"]["component"] == "ChoicePicker"
    assert comps["field_date_of_birth"]["component"] == "DateTimeInput"
    assert comps["field_consent"]["component"] == "CheckBox"
    assert "field_full_name" not in comps  # already given in the chat: not asked again
    # Every child reference points at a component that exists (renderer integrity).
    for c in create["components"]:
        for child in c.get("children", []) + ([c["child"]] if "child" in c else []):
            assert child in comps


def test_form_rejects_bad_input_server_side(wa):
    client, _, _ = wa
    token = start_case(client)
    bad = valid_context() | {"pan_number": "ABC", "loan_amount": "10", "consent": False}
    msgs = jsonl(client.post(f"/forms/{token}/a2ui", json=action(bad)))
    errors = next(m["updateDataModel"]["value"] for m in msgs if m["updateDataModel"]["path"] == "/errors")
    assert errors["pan_number"] and errors["loan_amount"] and errors["consent"]
    assert server.rm.engine.store.get_case(f"wa:{CUSTOMER}").form_submitted_at is None


def test_form_submit_saves_and_continues_in_chat(wa):
    client, _, sent = wa
    token = start_case(client)
    msgs = jsonl(client.post(f"/forms/{token}/a2ui", json=action(valid_context())))
    assert msgs[0] == {"version": "1.0", "deleteSurface": {"surfaceId": "application_form"}}
    case = server.rm.engine.store.get_case(f"wa:{CUSTOMER}")
    assert case.form_data["pan_number"] == "ABCDE1234F" and case.form_data["monthly_income"] == 62000
    assert case.form_data["full_name"] == "Ravi Kumar Sharma"  # known from the chat, saved with the answers
    assert "application details" in sent[-1]["text"]["body"]  # customer told on WhatsApp
    assert "forms/" not in sent[-1]["text"]["body"]            # form no longer listed as pending


def test_forged_or_unknown_form_token(wa):
    client, _, _ = wa
    assert client.get("/forms/abc.def").status_code == 404
    assert client.get(f"/forms/{forms.make_token('other-secret', 'wa:1')}").status_code == 404


async def test_form_vs_document_mismatch_goes_to_rm():
    from datetime import datetime
    from zoneinfo import ZoneInfo
    from tests.helpers import AADHAAR, SLIP, STMT_A, STMT_B
    from vrm.core.config import load_config
    from vrm.core.engine import Engine
    from vrm.core.store import Store
    llm = FakeLLM()
    now = datetime(2026, 11, 27, 10, 0, tzinfo=ZoneInfo("Asia/Kolkata"))
    eng = Engine(load_config("config/northstar_finance.yaml"), Store(":memory:"), llm, clock=lambda: now,
                 form_url=lambda cid: "https://f/x")
    await eng.on_start("c1", None)
    await eng.on_choice("c1", "personal_loan")
    await eng.on_text("c1", "Ravi Kumar Sharma")
    values = {"pan_number": "ZZZZZ9999Z", "monthly_income": 90000.0, "date_of_birth": "1990-04-12"}
    for d in (PAN, AADHAAR, SLIP, STMT_A, STMT_B):
        llm.docs.append(d)
        out = await eng.on_file("c1", b"x", "image/jpeg")
    assert "Application form" in out[0].text      # documents done, form still pending
    out = await eng.submit_form("c1", values)
    reasons = eng.store.get_case("c1").rm_reasons
    assert any("PAN" in r and "ZZZZZ9999Z" in r for r in reasons)
    assert any("salary" in r.lower() for r in reasons)          # 90,000 vs 62,000 > 20% tolerance
    assert not any("birth" in r.lower() for r in reasons)
    assert eng.store.get_case("c1").stage == "needs_rm"


# ---------------------------------------------------------------- Email
def make_email(body="Hello", sender="ravi@example.com", attach=None, auth="dkim=pass", **headers):
    m = EmailMessage()
    m["From"] = f"Ravi Sharma <{sender}>"
    m["To"] = "vrm@northstar.example"
    m["Subject"] = "Loan documents"
    m["Message-ID"] = "<abc@example.com>"
    if auth:
        m["Authentication-Results"] = f"mx.northstar.example; {auth} header.d=example.com"
    for k, v in headers.items():
        m[k.replace("_", "-")] = v
    m.set_content(body)
    if attach:
        m.add_attachment(attach, maintype="application", subtype="pdf", filename="pan.pdf")
    return m.as_bytes()


def test_email_parse_strips_quotes_and_reads_attachments():
    msg = parse(make_email("Here it is\n\nOn Tue, Virtual RM wrote:\n> Still needed: PAN", attach=b"%PDF-1"))
    assert msg.text == "Here it is" and msg.authenticated and not msg.automated
    assert msg.attachments == [("pan.pdf", "application/pdf", b"%PDF-1")]
    assert strip_quoted("Yes\n-- \nRavi\nSent from phone") == "Yes"


@pytest.fixture
def email_setup():
    from vrm.channels.dispatch import Dispatcher
    from vrm.core.config import load_config
    from vrm.core.engine import Engine
    from vrm.core.store import Store
    cfg = load_config("config/northstar_finance.yaml")
    llm = FakeLLM()
    eng = Engine(cfg, Store(":memory:"), llm)
    disp = Dispatcher(["em:anjali@northstar.example"])
    ch = EmailChannel(eng, disp, cfg.channels.email, address="vrm@northstar.example", password="x",
                      imap_host="imap", smtp_host="smtp")
    sent = []
    ch._smtp_send = sent.append
    disp.register(ch)
    return ch, eng, llm, sent


async def test_email_conversation_threads_replies_and_takes_attachments(email_setup):
    ch, eng, llm, sent = email_setup
    await ch.handle_raw(make_email("Hi, I applied for a loan"))
    first = sent[-1]
    assert first["In-Reply-To"] == "<abc@example.com>" and first["Subject"] == "Re: Loan documents"
    assert "1. Personal Loan" in first.get_content()
    await ch.handle_raw(make_email("1"))
    await ch.handle_raw(make_email("Ravi Kumar Sharma"))
    assert "PAN card" in sent[-1].get_content()
    llm.docs.append(PAN)
    await ch.handle_raw(make_email("PAN attached", attach=b"%PDF-1"))
    assert "Got your PAN card" in sent[-1].get_content()


async def test_email_ignores_unauthenticated_and_automated_mail(email_setup):
    ch, _, _, sent = email_setup
    await ch.handle_raw(make_email(auth=None))
    await ch.handle_raw(make_email(Auto_Submitted="auto-replied"))
    await ch.handle_raw(make_email(sender="vrm@northstar.example"))
    assert sent == []


async def test_email_rm_briefing(email_setup):
    ch, _, _, sent = email_setup
    await ch.handle_raw(make_email("briefing please", sender="anjali@northstar.example"))
    assert "Good morning" in sent[-1].get_content()


# ---------------------------------------------------------------- Knowledge base
async def test_amazon_ses_logs_in_with_smtp_credentials_and_is_send_only(email_setup, monkeypatch):
    from vrm.channels import email as email_channel
    imap_channel, eng, _, _ = email_setup
    for k, v in {"EMAIL_ADDRESS": "vrm@northstar.example", "EMAIL_SMTP_HOST": "email-smtp.ap-south-1.amazonaws.com",
                 "EMAIL_SMTP_USER": "AKIAEXAMPLE", "EMAIL_SMTP_PASSWORD": "smtp-secret"}.items():
        monkeypatch.setenv(k, v)
    for k in ("EMAIL_PASSWORD", "EMAIL_IMAP_HOST"):
        monkeypatch.delenv(k, raising=False)
    logins, sent = [], []

    class FakeSMTP:
        def __init__(self, host, port, timeout):
            assert (host, port) == ("email-smtp.ap-south-1.amazonaws.com", 587)
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def starttls(self): pass
        def login(self, user, password): logins.append((user, password))
        def send_message(self, em): sent.append(em)

    monkeypatch.setattr(email_channel.smtplib, "SMTP", FakeSMTP)
    ch = EmailChannel.from_env(eng, imap_channel.dispatcher, eng.cfg.channels.email)
    assert not ch.reads_replies
    await ch.poll_forever()  # returns at once: no mailbox to read
    await ch.send("asha@example.com", email_channel.Outbound("customer", "Hello", "em:asha@example.com"), to_rm=False)
    assert logins == [("AKIAEXAMPLE", "smtp-secret")]
    assert sent[0]["From"].endswith("<vrm@northstar.example>")


def test_knowledge_base_scopes_documents_by_product():
    kb = KnowledgeBase("config/knowledge")
    pl = kb.for_product("personal_loan")
    assert "Foreclosure" in pl and "grievance" in pl.lower() and "GST registration" not in pl
    assert "Business Loan" in kb.for_product(None) and "Personal Loan" in kb.for_product(None)


def test_chat_instructions_carry_the_products_knowledge():
    llm = AgentsLLM("Northstar", "Anjali", KnowledgeBase("config/knowledge"), model="gpt-5.5")
    text = llm._chat_instructions(SimpleNamespace(context={"product_id": "business_loan"}), llm.virtual_rm)
    assert "PRODUCT KNOWLEDGE" in text and "<product_knowledge>" in text and "Business Loan" in text


async def test_product_question_before_choice_is_answered_and_choices_reoffered():
    from vrm.core.config import load_config
    from vrm.core.engine import Engine
    from vrm.core.store import Store
    llm = FakeLLM()
    eng = Engine(load_config("config/northstar_finance.yaml"), Store(":memory:"), llm)
    await eng.on_start("c1", None)
    out = await eng.on_text("c1", "what is the processing fee?")
    assert out[0].text == "(reply)" and [v for _, v in out[0].options] == ["personal_loan", "business_loan"]
    assert llm.contexts[-1]["product_id"] is None


# ---------------------------------------------------------------- Console API
def console_client():
    from vrm.console.api import make_router
    from fastapi import FastAPI
    app = FastAPI()
    app.include_router(make_router(server.rm.engine, server.rm.dispatcher, server.rm.knowledge, "k3y"))
    return TestClient(app)


def test_console_requires_key(wa):
    c = console_client()
    assert c.get("/api/overview").status_code == 401
    assert c.get("/api/overview", headers={"X-Console-Key": "wrong"}).status_code == 401


def test_console_overview_cases_and_rm_actions(wa):
    client, llm, sent = wa
    llm.wants_human = True
    post(client, [text("hi", "c1")])
    post(client, [{"from": CUSTOMER, "id": "c2", "type": "interactive",
                   "interactive": {"type": "button_reply", "button_reply": {"id": "personal_loan"}}}])
    post(client, [text("Ravi Kumar Sharma", "c3")])
    post(client, [text("Can you match another bank's rate?", "c4")])   # escalates via the AI stub
    c, hdr, cid = console_client(), {"X-Console-Key": "k3y"}, f"wa:{CUSTOMER}"

    o = c.get("/api/overview", headers=hdr).json()
    assert o["stages"]["needs_rm"] == 1 and o["needs_you"][0]["id"] == cid
    assert [f["label"] for f in o["funnel"]][0] == "Started"

    needs = c.get("/api/cases", params={"stage": "needs_rm"}, headers=hdr).json()
    assert needs[0]["rm_reasons"] and needs[0]["pending_documents"]
    detail = c.get(f"/api/cases/{cid}", headers=hdr).json()
    assert {r["status"] for r in detail["requirements"]} == {"pending"}
    assert any(e["kind"] == "escalation" for e in detail["timeline"])

    # RM replies on the customer's own channel
    assert c.post(f"/api/cases/{cid}/message", json={"text": "Hi Ravi, calling you at 11"}, headers=hdr).json()["ok"]
    assert sent[-1]["text"]["body"] == "Anjali: Hi Ravi, calling you at 11"

    # Hand back to the Virtual RM: reasons cleared, nudging resumes
    out = c.post(f"/api/cases/{cid}/resolve", json={"action": "return_to_collecting"}, headers=hdr).json()
    assert out["stage"] == "collecting" and out["rm_reasons"] == []
    assert c.post(f"/api/cases/{cid}/resolve", json={"action": "bogus"}, headers=hdr).status_code == 400

    cfg = c.get("/api/config", headers=hdr).json()
    assert "personal_loan" in cfg["products"] and "_common" in cfg["knowledge"]
    preview = c.get("/api/forms/business_loan/preview", headers=hdr).json()
    assert preview[0]["createSurface"]["surfaceId"] == "application_form"
    assert c.get("/api/activity", headers=hdr).json()[0]["customer_id"] == cid
