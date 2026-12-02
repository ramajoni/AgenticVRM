"""The PoC case spine: case API + URID, pinned config, conditional checklists, Telegram link binding with
consent, webhook de-duplication, opt-out, and delivery to a receiving system - no network.

Mapped to the PoC acceptance scenarios: (2) two applicant types, (4) duplicates and cross-case access,
(5) nudges only when permitted, (6) delivery only on acknowledgement.
"""
import asyncio
import smtplib
from datetime import datetime, timedelta
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from tests.helpers import PAN, SLIP, STMT_A, FakeLLM, FakeMail
from vrm.channels.dispatch import Dispatcher
from vrm.channels.telegram import TelegramChannel
from vrm.core import links
from vrm.core.config import load_config, parse_config
from vrm.core.engine import Engine
from vrm.core.store import Store
from vrm.integrations import cases_api, crm, mock_destination
from vrm.integrations.delivery import DeliveryService

CONFIG = "config/sbi_securities_poc.yaml"
IST = ZoneInfo("Asia/Kolkata")
SECRET, API_KEY, DEST_KEY = "link-secret", "case-api-key", "dest-key"
CHAT, OTHER_CHAT = "tg:1001", "tg:2002"


class Recorder:
    """A channel that records what the Virtual RM would send."""
    prefix = "tg"

    def __init__(self):
        self.sent = []

    async def send(self, local_id, msg, *, to_rm):
        self.sent.append((local_id, msg.text, [v for _, v in msg.options], to_rm))


@pytest.fixture
def s(monkeypatch):
    monkeypatch.setenv("DESTINATION_API_KEY", DEST_KEY)
    monkeypatch.delenv("DESTINATION_URL", raising=False)
    cfg = load_config(CONFIG)
    cfg.products["sample_personal_loan"].form_mode = "page"  # document flow; chat questions: own tests
    now = SimpleNamespace(t=datetime(2026, 8, 15, 11, 0, tzinfo=IST))
    store, llm = Store(":memory:"), FakeLLM()
    eng = Engine(cfg, store, llm, clock=lambda: now.t)
    disp, rec = Dispatcher(["tg:9999"]), Recorder()
    disp.register(rec)

    # mock receiving system, reached in-process; `lose_next_response` simulates a timeout after receipt
    dest_app = FastAPI()
    dest_app.include_router(mock_destination.make_router(store.db, DEST_KEY))
    asgi = httpx.ASGITransport(app=dest_app)
    net = SimpleNamespace(posts=0, lose_next_response=False, keys=[])

    async def transport(request: httpx.Request):
        if request.method == "POST":
            net.posts += 1
            net.keys.append(request.headers.get("idempotency-key"))
        response = await asgi.handle_async_request(request)
        if request.method == "POST" and net.lose_next_response:
            net.lose_next_response = False
            await response.aread()
            raise httpx.ReadTimeout("response lost", request=request)
        return response

    crm_updates = []

    async def on_change(case, status, ack):
        crm_updates.append((case.crm_id, status, ack))

    http = httpx.AsyncClient(transport=httpx.MockTransport(transport))
    delivery = DeliveryService(eng, disp, cfg.destination, http=http, on_change=on_change)
    dest = TestClient(dest_app)

    api = FastAPI()
    def linker(case):
        token = links.make_bind_token(SECRET, case.urid)
        return {"telegram": links.telegram_link("SbiVrmPocBot", token), "web": None, "token": token}

    api.include_router(cases_api.make_router(eng, API_KEY, linker=linker, delivery=delivery))
    tg = TelegramChannel(eng, disp, "", link_secret=SECRET, webhook_secret="hook-secret", app=FakeTelegramApp())
    return SimpleNamespace(eng=eng, store=store, llm=llm, now=now, rec=rec, delivery=delivery, net=net,
                           crm=crm_updates, dest=dest, api=TestClient(api), tg=tg, cfg=cfg)


class FakeTelegramApp:
    def __init__(self):
        self.bot, self.processed = None, []

    def add_handler(self, handler):
        pass

    async def process_update(self, update):
        self.processed.append(update.update_id)


def run(coro):
    return asyncio.run(coro)


def create(s, crm_ref="LEAD-1", profile=None):
    r = s.api.post("/cases", headers={"X-Api-Key": API_KEY},
                   json={"crm_ref": crm_ref, "product_id": "sample_personal_loan",
                         "customer": {"name": "Ravi Kumar Sharma"}, "profile": profile or {}})
    assert r.status_code in (200, 201), r.text
    return r.json()


def texts(s, chat=CHAT):
    return [t for cid, t, _, rm in s.rec.sent if f"tg:{cid}" == chat and not rm]


def onboard(s, profile=None, chat=CHAT):
    """Create a case, open its link in `chat`, agree, give the name. Returns the URID."""
    made = create(s, profile=profile)
    run(s.delivery.dispatcher.deliver(s.tg.bind(made["link"]["token"], chat, "Ravi")))
    run(s.delivery.dispatcher.deliver(run(s.eng.on_choice(chat, "consent:yes"))))
    run(s.delivery.dispatcher.deliver(run(s.eng.on_text(chat, "Ravi Kumar Sharma"))))
    return made["urid"]


# ---------------------------------------------------------------- case API, URID, pinned config
def test_case_api_creates_urid_case_with_link_and_pinned_config(s):
    assert s.api.post("/cases", json={"crm_ref": "X", "product_id": "sample_personal_loan"}).status_code == 401
    made = create(s)
    assert made["created"] is True and made["urid"].startswith("VRM260815-") and made["bound"] is False
    assert made["config_version"] == s.cfg.version and made["status"] == "new"
    assert made["link"]["telegram"].startswith("https://t.me/SbiVrmPocBot?start=" + made["urid"])
    assert links.read_bind_token(SECRET, made["link"]["token"]) == made["urid"]
    again = create(s)  # the CRM retries: same case, not a second one
    assert again["created"] is False and again["urid"] == made["urid"]
    r = s.api.post("/cases", headers={"X-Api-Key": API_KEY}, json={"crm_ref": "Y", "product_id": "nope"})
    assert r.status_code == 422
    assert s.api.get("/cases/VRM000000-AAAAAA", headers={"X-Api-Key": API_KEY}).status_code == 404


def test_case_keeps_its_config_version_when_the_config_changes(s):
    urid = onboard(s, profile={"employment_type": "salaried"})
    changed = s.cfg.source.replace("months_required: 3", "months_required: 6")
    s.eng.cfg = new = parse_config(changed)  # a new version is published
    s.eng._configs[new.version] = new
    case = s.store.get_case_by_urid(urid)
    assert case.config_version != new.version
    assert any("last 3 months" in r.name for r in s.eng._pending(CHAT, s.eng.product(case)))
    later = s.eng.create_linked_case("LEAD-2", "sample_personal_loan", "Neha", {})
    assert later.config_version == new.version


# ---------------------------------------------------------------- acceptance 2: two applicant types
def test_salaried_and_self_employed_get_different_checklists(s):
    onboard(s)  # no employment type from the CRM: it is asked
    assert texts(s)[-1].endswith("Are you salaried or self-employed?")
    run(s.delivery.dispatcher.deliver(run(s.eng.on_choice(CHAT, "self_employed"))))
    checklist = texts(s)[-1]
    assert "Income tax return" in checklist and "GST registration" in checklist and "salary slip" not in checklist
    status = s.api.get(f"/cases/{s.store.get_case(CHAT).urid}", headers={"X-Api-Key": API_KEY}).json()
    assert status["applicant"] == {"employment_type": "self_employed"}
    assert [r["id"] for r in status["requirements"]] == ["pan", "itr", "gst_certificate"]


def test_type_sent_by_the_crm_is_not_asked_again(s):
    onboard(s, profile={"employment_type": "Salaried"})  # CRM label, not the internal value
    checklist = texts(s)[-1]
    assert "salaried or self-employed" not in " ".join(texts(s))
    assert "Latest salary slip" in checklist and "Bank statement, last 3 months" in checklist and "ITR" not in checklist


# ---------------------------------------------------------------- binding, consent, acceptance 4
def test_link_asks_consent_first_and_another_chat_joins_the_same_application(s):
    made = create(s)
    out = s.tg.bind(made["link"]["token"], CHAT, "Ravi")
    assert made["urid"] in out[0].text and "Do you agree?" in out[1].text  # the welcome, then a short consent card
    assert out[0].text.startswith(f"Hi Ravi,\n\nYour loan application ({made['urid']}) is under process.")
    assert [v for _, v in out[1].options] == ["consent:yes", "consent:no"]
    assert s.store.get_case(CHAT).urid == made["urid"] and s.store.get_case(f"urid:{made['urid']}") is None
    assert run(s.eng.on_file(CHAT, b"img", "image/jpeg"))[1].text.startswith("Before we start")  # nothing before consent
    joined = s.tg.bind(made["link"]["token"], OTHER_CHAT, "Ravi")  # the same link opened in another chat
    assert "Welcome back" in joined[0].text and made["urid"] in joined[0].text
    assert joined[0].customer_id == OTHER_CHAT and "Before we start" in joined[1].text  # answered where they are
    assert s.store.get_case(OTHER_CHAT).customer_id == CHAT  # one application, one context
    assert any("also connected on Telegram" in e["text"] for e in s.store.timeline(CHAT))
    assert "Before we start" in s.tg.bind(made["link"]["token"], CHAT, "Ravi")[0].text  # same chat: resumes
    token = made["link"]["token"]
    forged = token[:-1] + ("1" if token.endswith("0") else "0")  # always a different signature
    assert "invalid or has expired" in s.tg.bind(forged, CHAT, "Ravi")[0].text


def test_declined_consent_stops_everything_until_start(s):
    made = create(s)
    s.tg.bind(made["link"]["token"], CHAT, "Ravi")
    out = run(s.eng.on_choice(CHAT, "consent:no"))
    case = s.store.get_case(CHAT)
    assert case.opted_out_at and case.stage == "needs_rm" and "won't collect anything" in out[0].text
    again = run(s.eng.on_text(CHAT, "START"))
    assert "Do you agree" not in again[0].text and [v for _, v in again[0].options] == ["consent:yes", "consent:no"]


def test_telegram_voice_note_is_transcribed_and_handled_as_text(s):
    class Speech:
        async def transcribe(self, data, mime, language="unknown"):
            assert mime == "audio/ogg"
            return "Ravi Kumar Sharma", "hi-IN"

    made = create(s)
    s.tg.bind(made["link"]["token"], CHAT, "Ravi")
    run(s.eng.on_choice(CHAT, "consent:yes"))
    s.tg.speech = Speech()
    out = run(s.tg.handle_voice(CHAT, b"OggS...", "audio/ogg"))
    assert s.store.get_case(CHAT).full_name == "Ravi Kumar Sharma" and out[0].text.endswith("salaried or self-employed?")
    assert ("in", "voice", "Ravi Kumar Sharma") in [(e["direction"], e["kind"], e["text"]) for e in s.store.timeline(CHAT)]


def test_telegram_webhook_needs_the_secret_and_ignores_repeats(s):
    app = FastAPI()
    app.include_router(s.tg.router)
    c = TestClient(app)
    update = {"update_id": 777, "message": {"message_id": 1, "date": 0, "chat": {"id": 1001, "type": "private"},
                                            "text": "hi"}}
    assert c.post("/webhooks/telegram", json=update).status_code == 401
    assert c.post("/webhooks/telegram", json=update, headers={"X-Telegram-Bot-Api-Secret-Token": "x"}).status_code == 401
    ok = {"X-Telegram-Bot-Api-Secret-Token": "hook-secret"}
    assert c.post("/webhooks/telegram", json=update, headers=ok).json() == {"ok": True}
    assert c.post("/webhooks/telegram", json=update, headers=ok).json()["duplicate"] is True
    assert s.tg.app.processed == [777]


# ---------------------------------------------------------------- acceptance 5: nudges only when permitted
def test_opt_out_and_completion_suppress_nudges(s):
    onboard(s, profile={"employment_type": "salaried"})
    s.now.t += timedelta(hours=2)
    assert [m.customer_id for m in run(s.eng.due_nudges())] == [CHAT]  # idle, permitted: nudged
    run(s.eng.on_text(CHAT, "STOP"))
    s.now.t += timedelta(hours=2)
    assert run(s.eng.due_nudges()) == []  # opted out
    assert "Welcome back" in run(s.eng.on_text(CHAT, "start"))[0].text
    s.now.t += timedelta(hours=2)
    assert len(run(s.eng.due_nudges())) == 1
    s.now.t = s.now.t.replace(hour=21)
    assert run(s.eng.due_nudges()) == []  # outside allowed hours
    unbound = s.eng.create_linked_case("LEAD-9", "sample_personal_loan", "Neha", {})
    s.now.t = s.now.t.replace(hour=11) + timedelta(days=1)
    assert all(m.customer_id != unbound.customer_id for m in run(s.eng.due_nudges()))  # no chat to write to


# ---------------------------------------------------------------- acceptance 6: delivery only on acknowledgement
def ready_case(s):
    onboard(s, profile={"employment_type": "salaried"})
    s.llm.docs = [PAN, SLIP, STMT_A]
    for _ in range(3):
        run(s.delivery.dispatcher.deliver(run(s.eng.on_file(CHAT, b"img", "image/jpeg"))))
    case = s.store.get_case(CHAT)
    assert case.stage == "ready", (case.stage, case.rm_reasons)
    return case


def test_ready_case_is_delivered_with_an_idempotency_key_and_ack(s):
    case = ready_case(s)
    run(s.delivery.run_due())
    case = s.store.get_case(CHAT)
    assert case.stage == "delivered" and case.delivered_at
    status = s.delivery.status(case)
    assert status["status"] == "acknowledged" and status["ack_id"].startswith("ACK-")
    assert s.net.keys == [status["idempotency_key"]] and status["idempotency_key"].startswith(case.urid + ":")
    package = s.dest.get("/mock/destination/packages", headers={"X-Api-Key": DEST_KEY}).json()
    assert package[0]["urid"] == case.urid
    assert s.crm == [("LEAD-1", "delivered", status["ack_id"])]
    assert any("has been submitted" in t for t in texts(s))
    s.now.t += timedelta(hours=3)
    assert run(s.eng.due_nudges()) == []  # delivered: no more nudges


def test_destination_outage_is_retried_with_the_same_key(s):
    ready_case(s)
    s.dest.post("/mock/destination/mode", json={"mode": "fail"}, headers={"X-Api-Key": DEST_KEY})
    run(s.delivery.run_due())
    case = s.store.get_case(CHAT)
    assert case.stage == "delivering" and s.delivery.status(case)["status"] == "pending"  # sent, not delivered
    s.dest.post("/mock/destination/mode", json={"mode": "ok"}, headers={"X-Api-Key": DEST_KEY})
    run(s.delivery.run_due())
    assert s.net.posts == 1  # retry waits for its backoff
    s.now.t += timedelta(minutes=2)
    run(s.delivery.run_due())
    assert s.store.get_case(CHAT).stage == "delivered" and len(set(s.net.keys)) == 1 and s.net.posts == 2


def test_lost_response_is_reconciled_before_any_resend(s):
    ready_case(s)
    s.net.lose_next_response = True  # the destination stored it, but the answer never arrived
    run(s.delivery.run_due())
    assert s.delivery.status(s.store.get_case(CHAT))["status"] == "unknown"
    s.now.t += timedelta(minutes=2)
    run(s.delivery.run_due())
    case = s.store.get_case(CHAT)
    assert case.stage == "delivered" and s.net.posts == 1  # confirmed by asking, not by sending again
    assert any("confirmed after a timeout" in e["text"] for e in s.store.timeline(CHAT))


def test_refused_package_is_not_delivered_and_goes_to_the_rm(s):
    ready_case(s)
    s.dest.post("/mock/destination/mode", json={"mode": "reject"}, headers={"X-Api-Key": DEST_KEY})
    run(s.delivery.run_due())
    case = s.store.get_case(CHAT)
    assert case.stage == "needs_rm" and not case.delivered_at
    assert "refused the package: 422" in case.rm_reasons[-1]
    assert s.crm == [("LEAD-1", "delivery_failed", None)]


def test_reply_without_ack_is_not_a_delivery(s):
    ready_case(s)
    s.dest.post("/mock/destination/mode", json={"mode": "no_ack"}, headers={"X-Api-Key": DEST_KEY})
    run(s.delivery.run_due())
    case = s.store.get_case(CHAT)
    assert case.stage == "delivering" and s.delivery.status(case)["status"] == "unknown"



def test_welcome_template_fills_in_and_survives_a_typo(s):
    case = s.eng.create_linked_case("LEAD-W", "sample_personal_loan", "Asha Verma", {"employment_type": "salaried"},
                                    application_no="SBI-LN-2026-004817")
    text = s.eng.welcome(case, "Asha")
    assert text == ("Hi Asha,\n\nYour loan application (SBI-LN-2026-004817) is under process. Kindly submit the "
                    "following documents to expedite the process:\n- PAN card\n- Latest salary slip\n"
                    "- Bank statement, last 3 months")
    unknown = s.eng.create_linked_case("LEAD-X", "sample_personal_loan", None, {})
    text = s.eng.welcome(unknown, None)
    assert text.startswith(f"Hi there,\n\nYour loan application ({unknown.urid})")  # no number: the case reference
    assert text.endswith("- PAN card\n- A few more, depending on your answers to a quick question")
    s.cfg.client.welcome = "Welcome {greeting}, ref {ref}. {no_such_placeholder}Thanks."
    assert s.eng.welcome(case, None) == f"Welcome Hello, ref {case.urid}. Thanks."
    s.cfg.client.welcome = None  # built-in wording when the client sets none
    assert s.eng.welcome(case, "Asha").startswith("Hi Asha, I'm the Virtual RM at SBI Securities")


def test_crm_lead_brings_its_loan_application_number(s):
    from vrm.integrations.crm import open_linked_case
    lead = {"id": "LEAD-N", "firstName": "Ravi", "lastName": "Kumar", "cLoanProduct": "Sample Personal Loan",
            "cEmploymentType": "salaried", "cLoanApplicationNo": "  SBI-LN-2026-000123 "}
    assert asyncio.run(open_linked_case(s.eng, lead, lambda c: {"web": "x"}, None))
    case = s.store.open_case_for_crm("LEAD-N")
    assert case.application_no == "SBI-LN-2026-000123"
    assert "(SBI-LN-2026-000123)" in s.eng.welcome(case, "Ravi")



def test_case_api_keeps_the_customers_phone_for_calls(s):
    r = s.api.post("/cases", headers={"X-Api-Key": API_KEY}, json={
        "crm_ref": "LEAD-P", "product_id": "sample_personal_loan", "customer": {"name": "Asha", "phone": "098000 12345"}})
    made = r.json()
    assert made["has_phone"] is True
    assert s.store.get_case_by_urid(made["urid"]).phone == "919800012345"


# ---------------------------------------------------------------- one loan, one chat link, sent by email
def test_one_loan_is_one_case_with_one_unchanging_link(s):
    body = {"crm_ref": "LEAD-A", "application_no": "SBI-LN-9", "product_id": "sample_personal_loan",
            "customer": {"name": "Neha Kulkarni", "email": " Neha@Example.com "}}
    first = s.api.post("/cases", headers={"X-Api-Key": API_KEY}, json=body).json()
    again = s.api.post("/cases", headers={"X-Api-Key": API_KEY}, json=body | {"crm_ref": "LEAD-B"})
    assert again.status_code == 200 and again.json()["urid"] == first["urid"] and again.json()["created"] is False
    case = s.store.get_case_by_urid(first["urid"])
    assert case.email == "neha@example.com" and first["has_email"] is True
    token = links.case_token(SECRET, case)
    s.now.t += timedelta(days=3)
    assert links.case_token(SECRET, s.store.get_case_by_urid(first["urid"])) == token  # the same link days later
    assert links.read_bind_token(SECRET, token, now=s.now.t.timestamp()) == case.urid
    assert links.read_bind_token(SECRET, token, now=(case.created_at + timedelta(days=31)).timestamp()) is None


def test_new_case_emails_the_welcome_and_its_chat_link(s):
    from vrm.channels.invites import LinkMailer
    mail = FakeMail()
    mailer = LinkMailer(s.eng, mail, lambda c: {"web": f"https://vrm.example/chat?t={c.urid}"})
    case = s.eng.create_linked_case("LEAD-E", "sample_personal_loan", "Neha Kulkarni", {"employment_type": "salaried"},
                                    application_no="SBI-LN-2026-004902", email="neha@example.com")
    assert run(mailer.invite(case))
    to, subject, text, link, button = mail.sent[0]
    assert to == "neha@example.com" and subject == "Your SBI Securities loan application SBI-LN-2026-004902"
    assert text.startswith("Hi Neha,\n\nYour loan application (SBI-LN-2026-004902) is under process")
    assert "- PAN card\n- Latest salary slip" in text
    assert link == f"https://vrm.example/chat?t={case.urid}" and button == "Open your secure chat"
    assert "Emailed the chat link to neha@example.com" in [r["text"] for r in s.store.timeline(case.customer_id)]

    # SES refusing the message (e.g. sender not verified yet): the case carries on and the RM sees why
    refused = FakeMail(fail=smtplib.SMTPDataError(554, b"Message rejected: Email address is not verified."))
    other = s.eng.create_linked_case("LEAD-F", "sample_personal_loan", "Asha", {}, email="asha@example.com")
    assert not run(LinkMailer(s.eng, refused, lambda c: {"web": "https://x"}).invite(other))
    assert any("Could not email the chat link to asha@example.com: 554 Message rejected" in r["text"]
               for r in s.store.timeline(other.customer_id))
    no_email = s.eng.create_linked_case("LEAD-G", "sample_personal_loan", "Kiran", {})
    assert not run(mailer.invite(no_email)) and len(mail.sent) == 1


def test_crm_lead_gets_its_chat_link_by_email_and_a_second_lead_for_the_loan_reuses_the_case(s):
    from vrm.channels.invites import LinkMailer
    from vrm.integrations.crm import open_linked_case
    mail = FakeMail()

    def linker(c):
        url = f"https://vrm.example/chat?t={c.urid}"
        return {"web": url, "primary": url}

    lead = {"id": "LEAD-M", "firstName": "Neha", "lastName": "Kulkarni", "emailAddress": "neha@example.com",
            "cLoanProduct": "Sample Personal Loan", "cEmploymentType": "Salaried", "cLoanApplicationNo": "SBI-LN-7"}
    assert run(open_linked_case(s.eng, lead, linker, None, mailer=LinkMailer(s.eng, mail, linker)))
    assert [m[0] for m in mail.sent] == ["neha@example.com"] and "(SBI-LN-7)" in mail.sent[0][2]
    assert not run(open_linked_case(s.eng, lead | {"id": "LEAD-M2"}, linker, None, mailer=LinkMailer(s.eng, mail, linker)))
    assert len(mail.sent) == 1  # the same loan: no second case and no second email


def test_the_chat_link_can_be_emailed_again_once_ses_accepts_the_sender(s):
    from vrm.channels.invites import LinkMailer
    mail = FakeMail(fail=smtplib.SMTPDataError(554, b"Message rejected: Email address is not verified."))
    linker = lambda c: {"web": "https://vrm.example/chat?t=x"}  # noqa: E731
    app = FastAPI()
    app.include_router(cases_api.make_router(s.eng, API_KEY, linker=linker, mailer=LinkMailer(s.eng, mail, linker)))
    api = TestClient(app)
    case = s.eng.create_linked_case("LEAD-R", "sample_personal_loan", "Neha Kulkarni", {}, email="neha@example.com")
    r = api.post(f"/cases/{case.urid}/email-link", headers={"X-Api-Key": API_KEY})
    assert r.status_code == 502 and "Email address is not verified" in r.json()["detail"]
    mail.fail = None  # the sender has been verified in SES
    assert api.post(f"/cases/{case.urid}/email-link", headers={"X-Api-Key": API_KEY}).status_code == 200
    assert [m[0] for m in mail.sent] == ["neha@example.com"]
    no_email = s.eng.create_linked_case("LEAD-S", "sample_personal_loan", "Kiran", {})
    assert api.post(f"/cases/{no_email.urid}/email-link", headers={"X-Api-Key": API_KEY}).status_code == 409


# ---------------------------------------------------------------- one customer, one application, one context
def test_one_application_keeps_one_context_across_telegram_and_the_web_chat(s):
    from vrm.channels.dispatch import Dispatcher
    from vrm.core.engine import Outbound
    urid = onboard(s, profile={"employment_type": "salaried"})  # on Telegram: consent and name
    s.llm.docs.append(PAN)
    run(s.eng.on_file(CHAT, b"pan", "image/jpeg"))

    web = "wc:browser-1"  # the same customer opens the same link in the web chat
    out = s.eng.bind(urid, web, None)
    assert out[0].customer_id == web and "Welcome back, Ravi" in out[0].text
    assert "PAN card" not in out[-1].text and "Latest salary slip" in out[-1].text  # it knows what is done
    case = s.store.get_case(web)
    assert case.customer_id == CHAT and case.full_name == "Ravi Kumar Sharma" and case.consent_at
    assert s.eng.channels_of(case) == ["tg", "wc"]

    s.llm.docs.append(SLIP)  # a document sent on the web counts for the same application
    reply = run(s.eng.on_file(web, b"slip", "image/jpeg"))
    assert reply[0].customer_id == web and len(s.store.documents(CHAT)) == 2
    history = [r["text"] for r in s.store.timeline(web)]
    assert history == [r["text"] for r in s.store.timeline(CHAT)]  # one history, wherever it was written
    assert any("also connected on the web chat" in t for t in history)

    # messages the Virtual RM starts (reminders, RM replies) go where the customer last wrote
    rec = Recorder()
    disp = Dispatcher(route=s.eng.reach)
    disp.register(rec)
    run(disp.deliver([Outbound("customer", "Reminder 1", CHAT, kind="nudge")]))
    assert rec.sent == []  # last written from the web chat, which is not registered here
    s.llm.docs.append(STMT_A)
    run(s.eng.on_file(CHAT, b"statement", "application/pdf"))  # back on Telegram
    run(disp.deliver([Outbound("customer", "Reminder 2", CHAT, kind="nudge")]))
    assert [m[1] for m in rec.sent] == ["Reminder 2"]


def test_telegram_start_carries_on_a_linked_application(s):
    urid = onboard(s)
    out = s.eng.resume(CHAT)
    assert out and s.store.get_case(CHAT).urid == urid  # /start does not wipe the application


# ---------------------------------------------------------------- dynamic application questions
def _chat_case(s, name, profile, email=None, crm_ref="LEAD-Q"):
    s.cfg.products["sample_personal_loan"].form_mode = "chat"
    case = s.eng.create_linked_case(crm_ref, "sample_personal_loan", name, profile, email=email)
    s.eng.bind(case.urid, CHAT, name.split()[0])
    run(s.eng.on_choice(CHAT, "consent:yes"))
    return case


def test_questions_follow_the_applicants_answers(s):
    salaried = _chat_case(s, "Ravi Kumar Sharma", {"employment_type": "salaried"})
    run(s.eng.on_text(CHAT, "Ravi Kumar Sharma"))
    case = s.store.get_case(CHAT)
    assert [f.id for f, _, _ in s.eng.form_status(case)] == [
        "full_name", "date_of_birth", "pan_number", "email", "loan_amount", "tenure_months", "employer_name",
        "monthly_income", "consent"]
    other = s.eng.create_linked_case("LEAD-SE", "sample_personal_loan", "Kiran Rao", {"employment_type": "self_employed"})
    s.eng.bind(other.urid, OTHER_CHAT, "Kiran")
    se = s.store.get_case(OTHER_CHAT)
    ids = [f.id for f, _, _ in s.eng.form_status(se)]
    assert "business_name" in ids and "years_in_business" in ids and "employer_name" not in ids
    assert salaried.urid != se.urid


def test_chat_asks_only_what_is_not_known_and_documents_fill_in_the_rest(s):
    _chat_case(s, "Ravi Kumar Sharma", {"employment_type": "salaried"}, email="ravi@example.com")
    out = run(s.eng.on_text(CHAT, "Ravi Kumar Sharma"))
    # name (chat) and email (CRM) are known; PAN, date of birth, employer and salary will come from the documents
    assert "A few quick questions" in out[0].text and "How much would you like to borrow?" in out[0].text
    assert "Question 1 of 3\nHow much would you like to borrow?" in out[0].text
    out = run(s.eng.on_text(CHAT, "What is the interest rate?"))  # a question, not an answer
    assert out[0].text == "(reply)" and out[1].text.startswith("Meanwhile, back to your application.")
    assert "How much would you like to borrow?" in out[1].text
    out = run(s.eng.on_text(CHAT, "10 thousand"))
    assert out[0].text.startswith("Enter a number between 50,000 and 1,500,000.")  # checked like the form page
    out = run(s.eng.on_text(CHAT, "5 lakh"))
    assert "Over how many months" in out[0].text and [v for _, v in out[0].options] == ["12", "24", "36", "48"]
    out = run(s.eng.on_choice(CHAT, "36"))
    assert "Please confirm" in out[0].text and out[0].options == [("I confirm", "yes")] and "Question 3 of 3" in out[0].text
    out = run(s.eng.on_text(CHAT, "maybe"))
    assert out[0].text.startswith('Please reply "I confirm" to continue.')
    out = run(s.eng.on_choice(CHAT, "yes"))
    assert "all my questions for now" in out[0].text and "PAN card" in out[0].text
    case = s.store.get_case(CHAT)
    assert case.state == "collecting" and not case.form_submitted_at
    assert case.form_data == {"loan_amount": 500000.0, "tenure_months": "36", "consent": True}

    s.llm.docs = [PAN, SLIP, STMT_A]
    for blob in (b"pan", b"slip", b"statement"):
        out = run(s.eng.on_file(CHAT, blob, "image/jpeg"))
    case = s.store.get_case(CHAT)
    assert case.state == "done" and case.form_submitted_at  # nothing else had to be asked
    assert case.form_data | {} == {"full_name": "Ravi Kumar Sharma", "date_of_birth": "1990-04-12",
                                   "pan_number": "ABCDE1234F", "email": "ravi@example.com", "loan_amount": 500000.0,
                                   "tenure_months": "36", "employer_name": "Acme", "monthly_income": 62000,
                                   "consent": True}


def test_a_field_the_documents_did_not_give_is_asked_at_the_end(s):
    _chat_case(s, "Ravi Kumar Sharma", {"employment_type": "salaried"}, email="ravi@example.com")
    for answer in ("Ravi Kumar Sharma", "3 lakh", "24", "I confirm"):
        run(s.eng.on_text(CHAT, answer))
    # a salary slip the RM accepted by hand, without the employer's name on it
    s.store.add_document(CHAT, "salary_slip", "accepted", "salary_slip",
                         {"full_name": "Ravi K Sharma", "net_monthly_income": 62000}, [], s.now.t)
    s.llm.docs = [PAN, STMT_A]
    for blob in (b"pan", b"statement"):
        out = run(s.eng.on_file(CHAT, blob, "image/jpeg"))
    assert "Just a couple of questions to finish" in out[-1].text and "Which company do you work for?" in out[-1].text
    out = run(s.eng.on_text(CHAT, "Acme Industries"))
    case = s.store.get_case(CHAT)
    assert case.state == "done" and case.form_data["employer_name"] == "Acme Industries"


def test_chat_answers_are_understood_like_people_write_them():
    from datetime import date
    from vrm.core.config import FormField
    from vrm.core.forms import parse_chat_answer
    today = date(2026, 8, 15)
    amount = FormField(id="a", label="Amount", type="number", min=50000, max=1500000)
    assert parse_chat_answer(amount, "5 lakh", today) == (500000.0, None)
    assert parse_chat_answer(amount, "Rs 1.5 lakh", today) == (150000.0, None)
    assert parse_chat_answer(amount, "₹5,00,000/-", today) == (500000.0, None)
    dob = FormField(id="d", label="Date of birth", type="date")
    for written in ("12/04/1990", "12-04-1990", "12 April 1990", "April 12, 1990", "1990-04-12"):
        assert parse_chat_answer(dob, written, today) == ("1990-04-12", None), written
    assert parse_chat_answer(dob, "12/04/2030", today)[1] == "Date must be in the past."
    tenure = FormField(id="t", label="Tenure", type="choice", options=["12", "24", "36"])
    assert parse_chat_answer(tenure, "24 months", today) == ("24", None)
    pan = FormField(id="p", label="PAN", pattern="^[A-Z]{5}[0-9]{4}[A-Z]$")
    assert parse_chat_answer(pan, "abcde1234f", today) == ("ABCDE1234F", None)
    optional = FormField(id="o", label="Alternate phone", type="phone", required=False)
    assert parse_chat_answer(optional, "skip", today) == (None, None)


def test_rm_adds_a_customer_in_the_console_and_the_chat_link_is_emailed(s):
    from vrm.channels.invites import LinkMailer
    from vrm.console import api as console_api
    mail = FakeMail()
    linker = lambda c: {"web": f"https://vrm.example/chat?t={c.urid}", "telegram": None}  # noqa: E731
    app = FastAPI()
    app.include_router(console_api.make_router(s.eng, s.delivery.dispatcher, None, "ck", linker=linker,
                                               mailer=LinkMailer(s.eng, mail, linker)))
    console = TestClient(app)
    body = {"name": " Neha  Kulkarni ", "phone": "98000 12345", "email": "Neha@Example.com",
            "application_no": "SBI-LN-77", "product_id": "sample_personal_loan",
            "profile": {"employment_type": "salaried"}}
    r = console.post("/api/cases", headers={"X-Console-Key": "ck"}, json=body)
    made = r.json()
    assert r.status_code == 201 and made["created"] and made["email_result"]["sent"] is True
    assert made["links"]["web"] == f"https://vrm.example/chat?t={made['urid']}" and made["name"] == "Neha Kulkarni"
    case = s.store.get_case_by_urid(made["urid"])
    assert case.phone == "919800012345" and case.email == "neha@example.com" and case.profile == {"employment_type": "salaried"}
    assert [m[0] for m in mail.sent] == ["neha@example.com"]
    again = console.post("/api/cases", headers={"X-Console-Key": "ck"}, json=body)
    assert again.status_code == 200 and again.json()["urid"] == made["urid"] and len(mail.sent) == 1  # one loan, one case
    bad = console.post("/api/cases", headers={"X-Console-Key": "ck"}, json=body | {"application_no": "X", "email": "not-an-email"})
    assert bad.status_code == 422
    assert console.post("/api/cases", json=body).status_code == 401


# ---------------------------------------------------------------- new case -> Telegram, when the number is known there
def test_customer_shares_their_number_on_telegram_and_their_application_is_found(s):
    case = s.eng.create_linked_case("LEAD-T1", "sample_personal_loan", "Ravi Kumar Sharma", {}, phone="919800012345")
    ack, out = s.tg.handle_contact(CHAT, 1001, 555, "+91 98000 12345", "Ravi")  # someone else's contact card
    assert "your own number" in ack and out == [] and s.store.telegram_address_for("919800012345") is None
    ack, out = s.tg.handle_contact(CHAT, 1001, 1001, "+91 98000 12345", "Ravi")
    assert ack == "Thanks, I found your application." and s.store.telegram_address_for("919800012345") == CHAT
    assert s.store.get_case(CHAT).urid == case.urid and "Before we start" in out[1].text


def test_a_new_case_starts_on_telegram_automatically_once_the_number_is_known(s):
    ack, _ = s.tg.handle_contact(CHAT, 1001, 1001, "9800012345", "Ravi")
    assert "saved" in ack and "message you here" in ack  # no application yet
    case = s.eng.create_linked_case("LEAD-T2", "sample_personal_loan", "Ravi Kumar Sharma", {}, phone="919800012345",
                                    application_no="SBI-LN-2026-000555")
    result = run(s.tg.welcome_new_case(case, "https://vrm.example/chat?t=x"))
    assert result == {"sent": True, "detail": "Welcome sent on Telegram."}
    started = s.store.get_case(CHAT)
    assert started.urid == case.urid and started.channel == "tg"
    welcome = texts(s)[-2]
    assert welcome.startswith("Hi Ravi,\n\nYour loan application (SBI-LN-2026-000555) is under process.")
    assert "Do you agree?" in texts(s)[-1]
    assert any("Welcome sent on Telegram automatically" in r["text"] for r in s.store.timeline(CHAT))

    # a second application while the first is open: the chat is told, with the link to continue it
    second = s.eng.create_linked_case("LEAD-T3", "sample_personal_loan", "Ravi Kumar Sharma", {}, phone="919800012345",
                                      application_no="SBI-LN-2026-000556")
    result = run(s.tg.welcome_new_case(second, "https://vrm.example/chat?t=second"))
    assert result["sent"] and "another open application" in result["detail"]
    assert "SBI-LN-2026-000556" in texts(s)[-1] and "https://vrm.example/chat?t=second" in texts(s)[-1]
    assert s.store.get_case_by_urid(second.urid).customer_id == f"urid:{second.urid}"  # not forced into the busy chat

    unknown = s.eng.create_linked_case("LEAD-T4", "sample_personal_loan", "Kiran", {}, phone="919811111111")
    assert run(s.tg.welcome_new_case(unknown))["sent"] is False


def test_telegram_shows_progress_on_status_and_formats_lists(s):
    onboard(s, profile={"employment_type": "salaried"})
    s.llm.docs.append(PAN)
    run(s.eng.on_file(CHAT, b"pan", "image/jpeg"))
    text = s.tg.status_text(CHAT)
    assert text.startswith("<b>Sample Personal Loan</b>\nRef VRM")
    assert "\u2705 Agree to continue" in text and "\u23f3 Documents \u2014 1 of 3 received" in text
    assert "\u2705 PAN card" in text and "\u25ab\ufe0f Latest salary slip" in text
    assert s.tg.status_text("tg:424242").startswith("You have no application here yet.")
    shown = s.tg.formatted("Still needed:\n- PAN card\n- Bank statement <3 months>\n\nQuestion 2 of 4\nWhat is your PAN?")
    assert shown == ("Still needed:\n\u2022 PAN card\n\u2022 Bank statement &lt;3 months&gt;\n\n<i>Question 2 of 4</i>\n"
                     "What is your PAN?")


# ---------------------------------------------------------------- the CRM record follows the case
class FakeCRM:
    """Stands in for EspoCRMClient: records each write to a lead; while `down`, the CRM takes nothing."""

    def __init__(self):
        self.writes, self.down, self.missing = [], False, set()

    async def update_lead(self, lead_id, **values):
        if self.down or lead_id in self.missing:
            return False
        self.writes.append((lead_id, values))
        return True

    def statuses(self):
        return [v["status"] for _, v in self.writes]


def test_the_crm_record_follows_the_case_from_link_to_delivery(s):
    fake = FakeCRM()
    sync = crm.CrmStatusSync(s.eng, fake)
    made = create(s, profile={"employment_type": "salaried"})
    run(sync.run())
    run(sync.run())  # nothing changed: nothing written again
    run(s.delivery.dispatcher.deliver(s.tg.bind(made["link"]["token"], CHAT, "Ravi")))
    run(s.delivery.dispatcher.deliver(run(s.eng.on_choice(CHAT, "consent:yes"))))
    run(s.delivery.dispatcher.deliver(run(s.eng.on_text(CHAT, "Ravi Kumar Sharma"))))
    run(sync.run())
    s.llm.docs = [PAN, SLIP, STMT_A]
    run(s.eng.on_file(CHAT, b"img", "image/jpeg"))
    run(sync.run())
    run(s.eng.on_file(CHAT, b"img", "image/jpeg"))
    run(s.eng.on_file(CHAT, b"img", "image/jpeg"))
    run(sync.run())
    run(s.delivery.run_due())
    run(sync.run())  # the delivery-time write is not wired in this fixture, so the sync catches it, with the ack
    assert fake.statuses() == ["Waiting for customer", "In progress: 0 of 3 documents",
                               "In progress: 1 of 3 documents", "Documents complete", "Delivered"]
    assert {lead for lead, _ in fake.writes} == {"LEAD-1"}
    assert fake.writes[-1][1]["ack"] == s.delivery.status(s.store.get_case(CHAT))["ack_id"]
    assert run(sync.run()) == 0 and len(fake.writes) == 5  # delivered: not checked again


def test_the_crm_shows_why_the_rm_is_needed_and_catches_up_after_an_outage(s):
    fake = FakeCRM()
    sync = crm.CrmStatusSync(s.eng, fake)
    onboard(s, profile={"employment_type": "salaried"})
    run(s.eng.on_text(CHAT, "I don't have a salary slip"))
    fake.down = True  # e.g. EspoCRM asleep
    assert run(sync.run()) == 0 and fake.writes == []
    fake.down = False
    assert run(sync.run()) == 0  # waits before trying that record again
    s.now.t += timedelta(seconds=crm.CrmStatusSync.RETRY_SECONDS + 1)
    assert run(sync.run()) == 1
    assert fake.statuses()[-1].startswith("Needs RM review: Customer says they cannot provide the salary slip")
    assert s.store.get_case(CHAT).crm_status == fake.statuses()[-1]


def test_a_refused_delivery_shows_as_delivery_failed_in_the_crm(s):
    fake = FakeCRM()
    sync = crm.CrmStatusSync(s.eng, fake)
    ready_case(s)
    s.dest.post("/mock/destination/mode", json={"mode": "reject"}, headers={"X-Api-Key": DEST_KEY})
    run(s.delivery.run_due())
    run(sync.run())
    assert fake.statuses() == ["Delivery failed"]


def test_a_lead_the_crm_does_not_have_is_logged_once_and_left_alone(s, caplog):
    calls = []

    def espo(request: httpx.Request):
        calls.append(request.url.path)
        return httpx.Response(404, headers={"X-Status-Reason": "Record SIM-1 not found."})

    client = crm.EspoCRMClient("http://espo.test", {}, http=httpx.AsyncClient(transport=httpx.MockTransport(espo)))
    sync = crm.CrmStatusSync(s.eng, client)
    create(s, crm_ref="SIM-1")  # a case API reference that is not an EspoCRM lead
    assert run(sync.run()) == 0
    s.now.t += timedelta(seconds=crm.CrmStatusSync.RETRY_SECONDS + 1)
    assert run(sync.run()) == 0
    assert calls == ["/api/v1/Lead/SIM-1"] and client.missing == {"SIM-1"}
    assert sum("CRM has no Lead SIM-1" in r.message for r in caplog.records) == 1
