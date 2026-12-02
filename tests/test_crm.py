"""CRM outreach: an EspoCRM Lead webhook opens a case and the Virtual RM writes first - no network."""
import asyncio
import hashlib
import hmac
import json
from datetime import timedelta
from types import SimpleNamespace

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from tests.helpers import FakeLLM
from vrm.channels.dispatch import Dispatcher
from vrm.channels.email import EmailChannel
from vrm.channels.whatsapp import WhatsAppChannel
from vrm.core.config import load_config
from vrm.core.engine import Engine
from vrm.core.store import Store
from vrm.integrations.crm import espocrm_signature, make_espocrm_router, normalize_phone

HOOK_ID, HOOK_SECRET = "6740aa000000000000000001", "hook-secret"
PHONE = "919800000002"


@pytest.fixture
def crm():
    """Engine + WhatsApp (fake Graph API) + email (fake SMTP) + the EspoCRM webhook route."""
    cfg = load_config("config/northstar_finance.yaml")
    cfg.nudge.allowed_hours = (0, 24)
    eng = Engine(cfg, Store(":memory:"), FakeLLM())
    disp = Dispatcher()
    wa_sent, mail_sent = [], []

    def graph(req: httpx.Request):
        wa_sent.append(json.loads(req.content))
        return httpx.Response(200, json={"messages": [{"id": "wamid.x"}]})

    wa = WhatsAppChannel(eng, disp, cfg.channels.whatsapp, token="t", phone_number_id="111", verify_token="v",
                         app_secret="app-secret", http=httpx.AsyncClient(transport=httpx.MockTransport(graph)))
    mail = EmailChannel(eng, disp, cfg.channels.email, address="vrm@northstar.example", password="x",
                        imap_host="imap", smtp_host="smtp")
    mail._smtp_send = mail_sent.append
    disp.register(wa)
    disp.register(mail)
    app = FastAPI()
    app.include_router(wa.router)
    app.include_router(make_espocrm_router(eng, disp, HOOK_ID, HOOK_SECRET))
    return SimpleNamespace(client=TestClient(app), eng=eng, disp=disp, wa_sent=wa_sent, mail_sent=mail_sent)


def lead(**kw):
    return {"id": "lead-1", "firstName": "Ravi", "lastName": "Sharma", "phoneNumber": "+91 98000 00002",
            "emailAddress": "Ravi@Example.com", "cLoanProduct": "Personal Loan", "status": "New"} | kw


def hook(client, records, secret=HOOK_SECRET):
    body = json.dumps(records).encode()
    return client.post("/crm/espocrm/webhook", content=body, headers={
        "Signature": espocrm_signature(HOOK_ID, secret, body), "Content-Type": "application/json"})


def wa_reply(client, body, mid):
    payload = json.dumps({"entry": [{"changes": [{"value": {
        "contacts": [{"wa_id": PHONE, "profile": {"name": "Ravi"}}],
        "messages": [{"from": PHONE, "id": mid, "type": "text", "text": {"body": body}}]}}]}]}).encode()
    sig = "sha256=" + hmac.new(b"app-secret", payload, hashlib.sha256).hexdigest()
    return client.post("/whatsapp/webhook", content=payload, headers={"x-hub-signature-256": sig})


def test_signature_matches_espocrm_format():
    # EspoCRM Sender::buildSignature: base64_encode("$webhookId:" . hash_hmac('sha256', $payload, $secretKey))
    import base64
    body = b'[{"id":"x"}]'
    digest = hmac.new(b"k", body, hashlib.sha256).hexdigest()
    assert espocrm_signature("w1", "k", body) == base64.b64encode(f"w1:{digest}".encode()).decode()


def test_bad_signature_rejected(crm):
    client, eng, wa_sent = crm.client, crm.eng, crm.wa_sent
    assert hook(client, [lead()], secret="wrong").status_code == 401
    assert eng.store.all_cases() == [] and wa_sent == []


def test_new_lead_gets_whatsapp_welcome_template(crm):
    client, eng, wa_sent = crm.client, crm.eng, crm.wa_sent
    r = hook(client, [lead()])
    assert r.json() == {"started": 1, "skipped": 0}
    case = eng.store.get_case(f"wa:{PHONE}")
    assert case.origin == "crm" and case.crm_id == "lead-1"
    assert case.product_id == "personal_loan" and case.state == "ask_name"
    # The customer has never written: free text would be refused by Meta, so it must be the template.
    tpl = wa_sent[-1]
    assert tpl["to"] == PHONE and tpl["type"] == "template" and tpl["template"]["name"] == "vrm_welcome"
    assert [p["text"] for p in tpl["template"]["components"][0]["parameters"]] == ["Ravi", "our Personal Loan"]


def test_reply_opens_window_and_flow_continues(crm):
    client, eng, wa_sent = crm.client, crm.eng, crm.wa_sent
    hook(client, [lead()])
    wa_reply(client, "Ravi Kumar Sharma", "m1")
    case = eng.store.get_case(f"wa:{PHONE}")
    assert case.full_name == "Ravi Kumar Sharma" and case.state == "collecting"
    assert wa_sent[-1]["type"] == "text" and "PAN card" in wa_sent[-1]["text"]["body"]


def test_nudge_before_any_reply_uses_template(crm):
    client, eng, wa_sent = crm.client, crm.eng, crm.wa_sent
    hook(client, [lead()])
    cid = f"wa:{PHONE}"
    two_hours_ago = eng.clock() - timedelta(hours=2)
    eng.store.update_case(cid, created_at=two_hours_ago, last_customer_at=two_hours_ago)
    asyncio.run(crm.disp.deliver(asyncio.run(eng.due_nudges())))
    assert wa_sent[-1]["type"] == "template" and wa_sent[-1]["template"]["name"] == "vrm_document_reminder"


def test_repeat_lead_does_not_restart_open_case(crm):
    client, eng, wa_sent = crm.client, crm.eng, crm.wa_sent
    hook(client, [lead()])
    wa_reply(client, "Ravi Kumar Sharma", "m1")
    n = len(wa_sent)
    r = hook(client, [lead(id="lead-2")])
    assert r.json() == {"started": 0, "skipped": 1} and len(wa_sent) == n
    assert eng.store.get_case(f"wa:{PHONE}").state == "collecting"


def test_email_only_lead_without_product_gets_email_choice(crm):
    client, eng, mail_sent = crm.client, crm.eng, crm.mail_sent
    hook(client, [lead(phoneNumber=None, cLoanProduct=None)])
    case = eng.store.get_case("em:ravi@example.com")
    assert case.state == "choose_product" and case.product_id is None
    mail = mail_sent[-1]
    assert mail["To"] == "ravi@example.com" and not mail["Subject"].lower().startswith("re:")
    assert "1. Personal Loan" in mail.get_content()


def test_lead_without_contact_is_skipped(crm):
    client, eng = crm.client, crm.eng
    r = hook(client, [lead(phoneNumber="", emailAddress=None)])
    assert r.json() == {"started": 0, "skipped": 1} and eng.store.all_cases() == []


@pytest.mark.parametrize("raw,expected", [
    ("+91 98000 00002", "919800000002"), ("9800000002", "919800000002"), ("09800000002", "919800000002"),
    ("0091-98000-00002", "919800000002"), ("+44 7700 900123", "447700900123"), ("12345", None), (None, None),
])
def test_normalize_phone(raw, expected):
    assert normalize_phone(raw, "91") == expected


def test_nameless_lead_is_not_greeted_by_its_phone_number(crm):
    client, eng = crm.client, crm.eng
    hook(client, [lead(firstName=None, lastName=None, name="+91 98000 00002")])  # how EspoCRM names it
    case = eng.store.get_case(f"wa:{PHONE}")
    assert case.display_name is None
    assert crm.wa_sent[-1]["template"]["components"][0]["parameters"][0]["text"] == "there"
