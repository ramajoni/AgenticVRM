"""Integrated follow-ups: a reminder or RM message for a customer whose chat cannot notify them (the web chat or
widget, or a link not opened yet) reaches their phone (WhatsApp, else SMS) and their inbox - no network."""
import asyncio
import json

import httpx

from tests.helpers import FakeLLM, FakeMail
from vrm.channels.dispatch import Dispatcher
from vrm.channels.invites import FollowUp, LinkMailer
from vrm.channels.karix import KarixSMS, KarixWhatsApp
from vrm.core.config import load_config
from vrm.core.engine import Engine, Outbound
from vrm.core.store import Store

PHONE = "919899000001"


def run(coro):
    return asyncio.run(coro)


class FakePhone:
    """Stands in for Karix WhatsApp or SMS: records each notice; `ok=False` makes Karix refuse it."""

    def __init__(self, label, ok=True):
        self.label, self.ok, self.sent = label, ok, []

    async def send_notice(self, engine, case, phone, link):
        self.sent.append((phone, link))
        word = "sent" if self.ok else "refused"
        return {"sent": self.ok, "detail": f"Message notice {word} on {self.label} to +{phone}."}


def setup(wa_ok=True, phone=PHONE, email="sahil@example.com", whatsapp=True, sms=True):
    cfg = load_config("config/sbi_securities_poc.yaml")
    eng = Engine(cfg, Store(":memory:"), FakeLLM())
    linker = lambda c: {"web": f"https://vrm.example/chat?t={c.urid}"}  # noqa: E731
    mail = FakeMail()
    wa, text = FakePhone("WhatsApp", ok=wa_ok), FakePhone("SMS")
    follow = FollowUp(eng, linker, LinkMailer(eng, mail, linker), wa if whatsapp else None, text if sms else None)
    case = eng.create_linked_case("LEAD-9", "sample_personal_loan", "Rohan Kapoor", {"employment_type": "salaried"},
                                  phone=phone, application_no="SBI-LN-9", email=email)
    return eng, follow, case, wa, text, mail


def kinds(eng, cid):
    return [(r["kind"], r["text"]) for r in eng.store.timeline(cid) if r["direction"] == "system"]


def test_an_rm_message_for_a_link_not_opened_yet_reaches_the_phone_and_the_inbox():
    eng, follow, case, wa, sms, mail = setup()
    disp = Dispatcher()
    disp.unopened = follow.relay  # as the app wires it
    run(disp.deliver([Outbound("customer", "Ramakrishnan: please upload your PAN card", case.customer_id, kind="rm")]))
    link = f"https://vrm.example/chat?t={case.urid}"
    assert wa.sent == [(PHONE, link)] and sms.sent == []  # one phone notice is enough
    assert mail.sent[0][0] == "sahil@example.com" and "please upload your PAN card" in mail.sent[0][2]
    assert mail.sent[0][3] == link
    assert ("whatsapp", f"Message notice sent on WhatsApp to +{PHONE}.") in kinds(eng, case.customer_id)
    assert follow.channels(case) == ["whatsapp", "email"]


def test_when_whatsapp_refuses_the_notice_goes_by_sms():
    eng, follow, case, wa, sms, mail = setup(wa_ok=False)
    run(follow.relay(Outbound("customer", "Reminder: two documents are still needed.", case.customer_id, kind="nudge")))
    assert len(wa.sent) == 1 and sms.sent == [(PHONE, f"https://vrm.example/chat?t={case.urid}")]
    assert [k for k, _ in kinds(eng, case.customer_id)][-3:] == ["whatsapp", "sms", "email"]


def test_a_web_chat_customer_gets_reminders_and_rm_messages_on_the_phone_too_but_not_every_reply():
    eng, follow, case, wa, sms, mail = setup()
    eng.bind(case.urid, "wc:browser-1", "Rohan")
    run(follow.relay(Outbound("customer", "Ramakrishnan: your statement looks good", "wc:browser-1", kind="rm")))
    assert len(wa.sent) == 1 and len(mail.sent) == 1
    run(follow.relay(Outbound("customer", "Got your PAN card.", "wc:browser-1")))  # the chat itself: no follow-up
    assert len(wa.sent) == 1 and len(mail.sent) == 1


def test_without_karix_or_a_phone_number_it_is_email_only_and_stop_means_nothing():
    eng, follow, case, wa, sms, mail = setup(whatsapp=False, sms=False)
    assert follow.channels(case) == ["email"]
    run(follow.relay(Outbound("customer", "Ramakrishnan: hello", case.customer_id, kind="rm")))
    assert wa.sent == sms.sent == [] and len(mail.sent) == 1

    eng, follow, case, wa, sms, mail = setup(phone=None)
    assert follow.channels(case) == ["email"]

    eng, follow, case, wa, sms, mail = setup()
    eng.store.update_case(case.customer_id, opted_out_at=eng.clock())
    run(follow.relay(Outbound("customer", "Ramakrishnan: hello", case.customer_id, kind="rm")))
    assert wa.sent == sms.sent == mail.sent == []


def test_karix_notices_use_their_own_registered_wording_else_the_link_wording():
    cfg = load_config("config/sbi_securities_poc.yaml")
    eng = Engine(cfg, Store(":memory:"), FakeLLM())
    case = eng.create_linked_case("L-1", "sample_personal_loan", "Neha Kulkarni", {}, phone="919800012345",
                                  application_no="SBI-LN-2026-000777")
    sent = []

    def handler(req):
        sent.append(json.loads(req.content))
        body = {"status": {"code": "200"}, "ackid": "1"} if "instaalerts.zone/httpapi" in str(req.url) \
            else {"statusCode": "200", "mid": "m-1"}
        return httpx.Response(200, json=body)

    http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    sms = KarixSMS(cfg.channels, key="k", sender="SBISEC", http=http)
    result = run(sms.send_notice(eng, case, "919800012345", "https://x"))
    assert result["detail"] == "Message notice sent by SMS to +919800012345."
    assert "needs a few documents" in sent[-1]["messages"][0]["text"]  # no notice text registered: the link text
    cfg.channels.sms.notice_text = "Dear {name}, you have a new message about loan {loan_no}: {link}"
    run(sms.send_notice(eng, case, "919800012345", "https://x"))
    assert sent[-1]["messages"][0]["text"] == "Dear Neha, you have a new message about loan SBI-LN-2026-000777: https://x"

    cfg.channels.karix_whatsapp.link_template = "vrm_chat_link"
    wa = KarixWhatsApp(cfg.channels, token="t", sender="918000000000", http=http)
    run(wa.send_notice(eng, case, "919800012345", "https://x"))
    assert sent[-1]["message"]["content"]["template"]["templateId"] == "vrm_chat_link"
    cfg.channels.karix_whatsapp.notice_template = "vrm_new_message"
    run(wa.send_notice(eng, case, "919800012345", "https://x"))
    assert sent[-1]["message"]["content"]["template"]["templateId"] == "vrm_new_message"
