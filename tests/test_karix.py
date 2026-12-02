"""Karix WhatsApp and SMS: the exact requests, how Karix's answers are read, and where the chat link goes - no network."""
import asyncio
import json

import httpx

from tests.helpers import FakeLLM
from vrm.channels.invites import link_route
from vrm.channels.karix import KarixSMS, KarixWhatsApp
from vrm.core.config import load_config
from vrm.core.engine import Engine
from vrm.core.store import Store


def run(coro):
    return asyncio.run(coro)


def setup(reply):
    cfg = load_config("config/sbi_securities_poc.yaml")
    eng = Engine(cfg, Store(":memory:"), FakeLLM())
    sent = []

    def handler(req):
        sent.append((str(req.url), dict(req.headers), json.loads(req.content)))
        return httpx.Response(reply[0], json=reply[1])

    http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    case = eng.create_linked_case("L-1", "sample_personal_loan", "Neha Kulkarni", {}, phone="919800012345",
                                  application_no="SBI-LN-2026-000777")
    return cfg, eng, case, http, sent


def test_sms_follows_karix_json_api_and_reads_its_answer():
    cfg, eng, case, http, sent = setup((200, {"status": {"code": "200", "desc": "Request Accepted"}, "ackid": "991"}))
    sms = KarixSMS(cfg.channels, key="sms-key", sender="SBISEC", http=http)
    result = run(sms.send_link(eng, case, "919800012345", "https://vrm.example/chat?t=x"))
    assert result == {"sent": True, "detail": "Chat link sent by SMS to +919800012345.", "id": "991"}
    url, headers, body = sent[0]
    assert url == "https://japi.instaalerts.zone/httpapi/JsonReceiver" and "authorization" not in headers
    assert body == {"ver": "1.0", "key": "sms-key", "messages": [{
        "dest": ["919800012345"], "send": "SBISEC",
        "text": "Dear Neha, your SBI Securities loan application SBI-LN-2026-000777 needs a few documents. "
                "Send them securely here: https://vrm.example/chat?t=x"}]}

    cfg, eng, case, http, sent = setup((200, {"status": {"code": "-106", "desc": "Invalid credentials"}, "ackid": "N/A"}))
    refused = run(KarixSMS(cfg.channels, key="bad", sender="SBISEC", auth="aws-key", http=http)
                  .send_link(eng, case, "919800012345", "https://x"))
    assert refused["sent"] is False and "key was rejected" in refused["detail"]
    assert sent[0][1]["authorization"] == "aws-key"


def test_whatsapp_sends_the_approved_template_with_the_link():
    cfg, eng, case, http, sent = setup((200, {"statusCode": "200", "statusDesc": "Successfully Accepted", "mid": "m-1"}))
    cfg.channels.karix_whatsapp.link_template = "vrm_chat_link"
    wa = KarixWhatsApp(cfg.channels, token="wa-token", sender="918000000000", webhook_id="1001", http=http)
    result = run(wa.send_link(eng, case, "919800012345", "https://vrm.example/chat?t=x"))
    assert result["sent"] and result["id"] == "m-1"
    url, headers, body = sent[0]
    assert url == "https://rcmapi.instaalerts.zone/services/rcm/sendMessage" and headers["authentication"] == "Bearer wa-token"
    message = body["message"]
    assert message["channel"] == "WABA" and message["recipient"]["to"] == "919800012345"
    assert message["content"]["template"] == {"templateId": "vrm_chat_link", "parameterValues": {
        "0": "Neha", "1": "SBI-LN-2026-000777", "2": "https://vrm.example/chat?t=x"}}
    assert message["sender"] == {"from": "918000000000"} and message["preferences"] == {"webHookDNId": "1001"}


def test_the_link_goes_to_the_best_channel_first():
    cfg, eng, case, http, sent = setup((200, {}))
    assert link_route(eng, case, set()) == []
    assert link_route(eng, case, {"whatsapp", "sms"}) == ["whatsapp", "sms"]
    eng.store.update_case(case.customer_id, email="neha@example.com")
    eng.store.save_telegram_contact("919800012345", "tg:5", "Neha", eng.clock())
    assert link_route(eng, eng.store.get_case(case.customer_id), {"whatsapp", "sms"}) == ["telegram", "whatsapp", "sms",
                                                                                            "email"]
