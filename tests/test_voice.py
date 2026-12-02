"""Voice calls to new CRM leads through Sarvam Voice Agents - fake Sarvam API, no network."""
import asyncio
import json
from datetime import datetime, timedelta
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from tests.helpers import FakeLLM
from vrm.channels.dispatch import Dispatcher
from vrm.channels.voice import SarvamVoice
from vrm.channels.whatsapp import WhatsAppChannel
from vrm.core.config import load_config
from vrm.core.engine import Engine
from vrm.core.store import Store
from vrm.integrations.crm import espocrm_signature, make_espocrm_router

HOOK_ID, HOOK_SECRET = "hook-1", "hook-secret"
PHONE, CID = "919800000002", "wa:919800000002"
IST = ZoneInfo("Asia/Kolkata")


@pytest.fixture
def v():
    cfg = load_config("config/northstar_finance.yaml")
    now = SimpleNamespace(t=datetime(2026, 11, 27, 11, 0, tzinfo=IST))  # 11:00, inside calling hours
    eng = Engine(cfg, Store(":memory:"), FakeLLM(), clock=lambda: now.t)
    disp = Dispatcher()
    wa_sent, calls = [], []
    sarvam_reply = SimpleNamespace(status=200, body={"attempt_id": "att-1"})

    def graph(req):
        wa_sent.append(json.loads(req.content))
        return httpx.Response(200, json={"messages": [{"id": "wamid.x"}]})

    def sarvam(req):
        calls.append((str(req.url), req.headers.get("x-api-key"), json.loads(req.content)))
        return httpx.Response(sarvam_reply.status, json=sarvam_reply.body)

    wa = WhatsAppChannel(eng, disp, cfg.channels.whatsapp, token="t", phone_number_id="111", verify_token="v",
                         app_secret="app-secret", http=httpx.AsyncClient(transport=httpx.MockTransport(graph)))
    disp.register(wa)
    voice = SarvamVoice(eng, disp, cfg.voice, api_key="sk_test", org_id="org1", workspace_id="ws1",
                        app_id="agent-app-123", app_version=3, connection_id="conn-1",
                        agent_phone_number="+918000000000", public_base_url="https://vrm.example",
                        secret="voice-secret", http=httpx.AsyncClient(transport=httpx.MockTransport(sarvam)))
    app = FastAPI()
    app.include_router(voice.router)
    app.include_router(make_espocrm_router(eng, disp, HOOK_ID, HOOK_SECRET, voice))
    return SimpleNamespace(client=TestClient(app), eng=eng, voice=voice, wa_sent=wa_sent, calls=calls,
                           now=now, sarvam_reply=sarvam_reply)


def new_lead(v, **kw):
    rec = {"id": "lead-1", "firstName": "Ravi", "lastName": "Sharma", "phoneNumber": "+91 98000 00002",
           "cLoanProduct": "Personal Loan"} | kw
    body = json.dumps([rec]).encode()
    return v.client.post("/crm/espocrm/webhook", content=body,
                         headers={"Signature": espocrm_signature(HOOK_ID, HOOK_SECRET, body)})


def call_result(v, status="connected", token=None, attempt="att-1", **kw):
    payload = {"attempt_id": attempt, "status": status, "app_id": "agent-app-123", "app_version": 3,
               "channel_info": {"channel_type": "v2v", "channel_provider": "exotel",
                                "agent_phone_number": "+918000000000"},
               "duration": 74.2 if status == "connected" else None,
               "interaction_id": "20261127/abc" if status == "connected" else None,
               "interaction_transcript": [{"role": "agent", "en_text": "Hello Ravi, calling from Northstar."},
                                          {"role": "user", "en_text": "Yes, I want the personal loan."}]
               if status == "connected" else None,
               "final_agent_variables": {"user_name": "Ravi Sharma", "preferred_language": "Hindi",
                                         "document_status": "agreed_to_share",
                                         "call_summary": "Wants a 3-year personal loan; will send PAN today."}
               if status == "connected" else None,
               "failure_reason": None if status == "connected" else "exotel: Phone number is registered under TRAI NDNC",
               "webhook_config": {"url": "https://vrm.example/voice/sarvam/webhook",
                                  "metadata": {"customer_id": CID, "token": token or v.voice.token(CID)}}} | kw
    return v.client.post("/voice/sarvam/webhook", json=payload)


def timeline(v):
    return [(r["direction"], r["kind"], r["text"]) for r in v.eng.store.timeline(CID)]


def test_new_lead_is_called_before_anything_is_written(v):
    assert new_lead(v).json() == {"started": 1, "skipped": 0}
    url, key, body = v.calls[-1]
    assert url == "https://apps.sarvam.ai/api/outbounds/v1/orgs/org1/workspaces/ws1/outbounds" and key == "sk_test"
    app = body["app_config"]
    assert app["app_id"] == "agent-app-123" and app["app_version"] == 3
    assert app["connection_config"] == {"connection_id": "conn-1", "agent_phone_number": "+918000000000"}
    assert app["agent_variables"] == {
        "user_name": "Ravi Sharma", "whatsapp_number": "+919800000002",
        "documents_pending": "PAN card, Address proof (Aadhaar, passport, voter ID or driving licence), "
                             "Latest salary slip, Bank statement, last 6 months",
        "document_status": "No documents received yet."}
    assert body["user_config"] == {"user_phone_number": "+919800000002"}
    assert body["webhook_config"]["url"] == "https://vrm.example/voice/sarvam/webhook"
    assert v.wa_sent == []  # the written follow-up waits for the call result
    assert v.eng.store.get_case(CID).voice_attempt_id == "att-1"


def test_connected_call_lands_in_case_then_whatsapp_follows(v):
    new_lead(v)
    assert call_result(v).json() == {"ok": True}
    events = timeline(v)
    assert ("system", "call", "Voice call connected (74s)") in events
    assert ("in", "call", "Yes, I want the personal loan.") in events
    assert ("system", "call", "Call summary: Wants a 3-year personal loan; will send PAN today.") in events
    # unchanged variables are left out; ones the agent added or changed become notes
    assert ("system", "call", "Call notes: preferred_language: Hindi; document_status: agreed_to_share") in events
    tpl = v.wa_sent[-1]
    assert tpl["type"] == "template" and tpl["template"]["name"] == "vrm_welcome"  # a call opens no WhatsApp window
    assert v.eng.store.get_case(CID).voice_attempt_id is None


def test_forged_or_repeated_result_is_ignored(v):
    new_lead(v)
    assert call_result(v, token="forged").status_code == 401
    assert call_result(v, attempt="att-other").json()["ok"] and v.wa_sent == []
    call_result(v)
    n = len(v.wa_sent)
    call_result(v)  # Sarvam sending the same result twice
    assert len(v.wa_sent) == n


def test_unanswered_call_still_gets_the_written_welcome(v):
    new_lead(v)
    call_result(v, status="no_answer")
    assert ("system", "call", "Voice call no answer: exotel: Phone number is registered under TRAI NDNC") in timeline(v)
    assert v.wa_sent[-1]["template"]["name"] == "vrm_welcome"


def test_agent_can_ask_for_the_rm(v):
    new_lead(v)
    call_result(v, final_agent_variables={"needs_rm": True, "needs_rm_reason": "Wants to negotiate the rate."})
    case = v.eng.store.get_case(CID)
    assert case.stage == "needs_rm" and case.rm_reasons == ["Wants to negotiate the rate."]


def test_outside_calling_hours_writes_instead(v):
    v.now.t = v.now.t.replace(hour=21)
    new_lead(v)
    assert v.calls == [] and v.wa_sent[-1]["template"]["name"] == "vrm_welcome"
    assert ("system", "call", "Outside calling hours: wrote instead of calling") in timeline(v)


def test_refused_call_falls_back_to_writing(v):
    v.sarvam_reply.status, v.sarvam_reply.body = 422, {"detail": [{"msg": "bad app_version"}]}
    assert new_lead(v).json() == {"started": 1, "skipped": 0}
    assert ("system", "call", "Voice call could not be placed; writing instead") in timeline(v)
    assert v.wa_sent[-1]["template"]["name"] == "vrm_welcome"


def test_language_override_and_lead_without_phone(v):
    v.voice.cfg.initial_language = "Hindi"
    new_lead(v)
    assert v.calls[-1][2]["app_config"]["app_overrides"] == {"initial_language_name": "Hindi"}
    new_lead(v, id="lead-2", phoneNumber=None, emailAddress="neha@example.com", firstName="Neha")
    assert len(v.calls) == 1  # email-only lead: nothing to call


def test_rm_can_call_a_case_from_the_console(v):
    from vrm.console.api import make_router
    app = FastAPI()
    app.include_router(make_router(v.eng, v.voice.dispatcher, None, "ck", v.voice))
    rm = TestClient(app)
    v.eng.open_crm_case(CID, "Rohan Kapoor", None, crm_id="lead-9")
    assert rm.get(f"/api/cases/{CID}", headers={"X-Console-Key": "ck"}).json()["can_call"] is True
    r = rm.post(f"/api/cases/{CID}/call", headers={"X-Console-Key": "ck"})
    assert r.json() == {"ok": True, "attempt_id": "att-1"}
    body = v.calls[-1][2]
    assert body["user_config"]["user_phone_number"] == "+919800000002"
    assert body["app_config"]["agent_variables"]["document_status"] == "Product not chosen yet."
    assert ("system", "rm", "Anjali asked the Virtual RM to call") in timeline(v)


def test_console_call_refuses_outside_hours_and_without_phone(v):
    from vrm.console.api import make_router
    app = FastAPI()
    app.include_router(make_router(v.eng, v.voice.dispatcher, None, "ck", v.voice))
    rm = TestClient(app)
    v.eng.open_crm_case(CID, "Rohan", None)
    v.eng.open_crm_case("em:neha@example.com", "Neha", None)
    assert rm.post("/api/cases/em:neha@example.com/call", headers={"X-Console-Key": "ck"}).status_code == 400
    v.now.t = v.now.t.replace(hour=22)
    assert rm.post(f"/api/cases/{CID}/call", headers={"X-Console-Key": "ck"}).status_code == 409
    assert v.calls == []


def test_instant_hang_up_is_not_treated_as_a_conversation(v):
    new_lead(v)
    call_result(v, duration=0.97, interaction_transcript=[], final_agent_variables={}, status="connected")
    assert ("system", "call", "Voice call picked up but the customer did not speak (1s)") in timeline(v)
    welcome = [e for e in timeline(v) if e[1] == "outreach"][-1][2]
    assert "speaking with me" not in welcome


# ---------------------------------------------------------------- calls on any case with a phone (PoC: Telegram, web chat)
def test_a_telegram_case_with_a_phone_can_be_called(v):
    from vrm.console.api import make_router
    app = FastAPI()
    app.include_router(make_router(v.eng, v.voice.dispatcher, None, "ck", v.voice))
    rm = TestClient(app)
    case = v.eng.create_linked_case("CRM-5", "personal_loan", "Asha Verma", {}, phone="919800055555")
    v.eng.bind(case.urid, "tg:4242", "Asha")
    assert rm.get("/api/cases/tg:4242", headers={"X-Console-Key": "ck"}).json()["can_call"] is True
    assert rm.post("/api/cases/tg:4242/call", headers={"X-Console-Key": "ck"}).json()["attempt_id"] == "att-1"
    assert v.calls[-1][2]["user_config"] == {"user_phone_number": "+919800055555"}


def test_after_a_call_a_customer_mid_conversation_gets_thanks_and_their_next_step(v):
    case = v.eng.create_linked_case("CRM-6", "personal_loan", "Asha Verma", {}, phone="919800066666")
    v.now.t += timedelta(minutes=10)  # the customer opens the link a little later
    v.eng.bind(case.urid, "tg:5151", "Asha")
    asyncio.run(v.eng.on_text("tg:5151", "Asha Verma"))  # now collecting documents
    out = v.eng.record_call("tg:5151", status="connected", duration=40,
                            transcript=[("agent", "Hello"), ("user", "Yes, I will send them today.")], variables={})
    assert out[0].text == "Thank you for speaking with me just now." and "Still needed" in out[1].text
    out = v.eng.record_call("tg:5151", status="no_answer")
    assert [m.text for m in out] == ["We tried to call you just now. You can carry on here whenever it suits you."]
    unbound = v.eng.create_linked_case("CRM-7", "personal_loan", "Neha", {}, phone="919800077777")
    assert v.eng.record_call(unbound.customer_id, status="no_answer") == []  # no chat to write to yet


def test_call_results_are_fetched_when_the_webhook_cannot_reach_us(v):
    import httpx as _httpx
    calls = []

    def sarvam(req):
        calls.append(str(req.url))
        if req.method == "POST":
            return _httpx.Response(200, json={"attempt_id": "att-9"})
        if req.url.path.endswith("/attempts"):
            items = [{"attempt_id": "att-9", "connectivity_status": "connected", "end_datetime": "2026-11-27T11:56:10",
                      "duration_in_seconds": 61.0, "interaction_id": "20261127/x-1", "failure_reason": "NO_FAILURE_REASON",
                      "agent_variables": {"call_summary": "Agreed to share documents today."}},
                     {"attempt_id": "att-ringing", "connectivity_status": "connected", "end_datetime": None}]
            return _httpx.Response(200, json={"items": items})
        if "/transcripts/" in req.url.path:
            return _httpx.Response(200, json={"messages": [{"role": "assistant", "content": "Namaste"},
                                                           {"role": "user", "content": "Haan ji, bhej dungi."}]})
        return _httpx.Response(404)

    v.voice.http = _httpx.AsyncClient(transport=_httpx.MockTransport(sarvam))
    v.voice.cfg.summary_variable = "call_summary"
    new_lead(v)
    assert v.eng.store.get_case(CID).voice_attempt_id == "att-9"
    assert asyncio.run(v.voice.reconcile()) == 1
    events = timeline(v)
    assert ("in", "call", "Haan ji, bhej dungi.") in events
    assert ("system", "call", "Call summary: Agreed to share documents today.") in events
    assert v.eng.store.get_case(CID).voice_attempt_id is None
    assert asyncio.run(v.voice.reconcile()) == 0  # nothing left waiting
    assert any("/transcripts/20261127%2Fx-1" in u for u in calls)  # the id's slash is encoded


# ---------------------------------------------------------------- what the calling agent promises is kept
def test_the_agent_is_told_where_the_upload_link_will_really_go(v):
    from vrm.channels.voice import build_agent_variables, follow_up_channel
    case = v.eng.create_linked_case("CRM-F1", "personal_loan", "Asha Verma", {}, phone="919800066666")
    assert follow_up_channel(v.eng, case, ()) == ""  # nothing to send it on: the agent must not promise WhatsApp
    v.eng.store.update_case(case.customer_id, email="asha@example.com")
    assert follow_up_channel(v.eng, v.eng.store.get_case(case.customer_id), ()) == "email"
    asha = v.eng.store.get_case(case.customer_id)
    assert follow_up_channel(v.eng, asha, {"sms"}) == "SMS" and follow_up_channel(v.eng, asha, {"whatsapp", "sms"}) == "WhatsApp"
    v.eng.store.save_telegram_contact("919800066666", "tg:77", "Asha", v.now.t)
    assert follow_up_channel(v.eng, asha, {"whatsapp"}) == "Telegram"  # she linked Telegram: the chat starts there
    v.voice.cfg.agent_variables = {"user_name": "customer_name", "follow_up_channel": "follow_up_channel",
                                   "documents_pending": "documents_needed"}
    other = v.eng.create_linked_case("CRM-F9", "personal_loan", "Ravi Rao", {}, phone="919800099999")
    sent = build_agent_variables(v.eng, v.voice.cfg, other.customer_id, channels={"whatsapp"})
    assert sent["user_name"] == "Ravi Rao" and sent["follow_up_channel"] == "WhatsApp"


def test_a_number_confirmed_on_the_call_is_kept_for_whatsapp(v):
    new_lead(v)
    call_result(v, final_agent_variables={"user_name": "Ravi Sharma", "whatsapp_number": "+91 98111 22233",
                                          "call_outcome": "agreed", "call_summary": "Will share PAN and slip."})
    assert v.eng.store.get_case(CID).whatsapp == "919811122233"
    assert ("system", "call", "WhatsApp number confirmed on the call: +919811122233") in timeline(v)


def test_after_a_call_the_promised_link_goes_out_or_the_rm_is_asked(v):
    import asyncio
    case = v.eng.create_linked_case("CRM-F2", "personal_loan", "Kiran Rao", {}, phone="919800077777",
                                    email="kiran@example.com")
    sent = []

    async def announce(c):
        sent.append(c.urid)
        return {"email": {"sent": True}}

    v.voice.follow_up = announce
    asyncio.run(v.voice._follow_up(case.customer_id, "connected"))
    assert sent == [case.urid] and v.eng.store.get_case_by_urid(case.urid).stage != "needs_rm"
    asyncio.run(v.voice._follow_up(case.customer_id, "no_answer"))  # nobody heard a promise
    assert sent == [case.urid]

    async def nowhere(c):
        return {"telegram": {"sent": False}}

    v.voice.follow_up = nowhere
    other = v.eng.create_linked_case("CRM-F3", "personal_loan", "Meena Iyer", {}, phone="919800088888")
    asyncio.run(v.voice._follow_up(other.customer_id, "connected"))
    stuck = v.eng.store.get_case_by_urid(other.urid)
    assert stuck.stage == "needs_rm" and any("promised on the call" in r for r in stuck.rm_reasons)
