"""One message, shaped per channel; the channel picker; answers to questions around the documents - no network."""
import asyncio
from datetime import datetime
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

from tests.helpers import FakeLLM
from vrm.channels.dispatch import Dispatcher
from vrm.channels.picker import ChannelPicker
from vrm.channels.style import ChannelStyle, keeps_facts, rules
from vrm.core.config import load_config
from vrm.core.engine import Engine, Outbound
from vrm.core.store import Store

IST = ZoneInfo("Asia/Kolkata")
LINK = "https://vrm.example.in/c/abc123"
CHECKLIST = ("Hi Ravi, your loan application (SBI-LN-2026-1) is under process. Please send:\n"
             "- PAN card\n- Latest salary slip\n- Bank statement, last 3 months\n"
             f"Open your chat here: {LINK}")


def run(coro):
    return asyncio.run(coro)


class Recorder:
    def __init__(self, prefix):
        self.prefix, self.sent = prefix, []

    async def send(self, local_id, msg, *, to_rm):
        self.sent.append((local_id, msg.text, to_rm))


class RewritingLLM(FakeLLM):
    """adapt() returns `reply` (or raises `fail`); counts calls."""

    def __init__(self, reply=None, fail=None, pick=None):
        super().__init__()
        self.reply, self.fail, self.pick, self.calls, self.picks = reply, fail, pick, 0, []

    async def adapt(self, text, channel, guide):
        self.calls += 1
        if self.fail:
            raise self.fail
        return self.reply

    async def pick_channel(self, context):
        self.picks.append(context)
        return self.pick or {}


@pytest.fixture
def e():
    cfg = load_config("config/sbi_securities_poc.yaml")
    cfg.products["sample_personal_loan"].form_mode = "page"
    now = SimpleNamespace(t=datetime(2026, 8, 15, 11, 0, tzinfo=IST))
    llm = FakeLLM()
    eng = Engine(cfg, Store(":memory:"), llm, clock=lambda: now.t)
    return SimpleNamespace(eng=eng, llm=llm, now=now, cfg=cfg)


# ---------------------------------------------------------------- rules: same content, the channel's form
def test_web_chat_email_and_telegram_keep_the_message_as_written():
    for channel in ("wc", "em", "tg"):
        assert rules(CHECKLIST, channel) == CHECKLIST


def test_whatsapp_uses_its_own_bullets_and_italics():
    out = rules("Question 2 of 5\nWhat is your PAN?\n- one\n- two", "wa")
    assert out == "_Question 2 of 5_\nWhat is your PAN?\n• one\n• two"


def test_sms_is_one_short_paragraph_and_keeps_the_link():
    out = rules(CHECKLIST, "sms")
    assert "\n" not in out and "PAN card, Latest salary slip and Bank statement, last 3 months." in out
    short = rules(CHECKLIST, "sms", limit=120)
    assert len(short) <= 120 + 5 and short.endswith(LINK) and "SBI-LN-2026-1" in short


def test_voice_is_spoken_without_links_or_list_marks():
    out = rules("Question 2 of 5\nWhat is your PAN?\n" + CHECKLIST, "voice")
    assert out.startswith("Question 2. What is your PAN?")
    assert "http" not in out and out.endswith("The link is in your chat.") and "- " not in out


def test_a_rewrite_must_keep_every_fact():
    assert keeps_facts(CHECKLIST, f"Ravi, SBI-LN-2026-1 needs PAN, salary slip, 3 months' statement: {LINK}", "wa")
    assert not keeps_facts(CHECKLIST, f"Ravi, please send your documents: {LINK}", "wa")       # reference dropped
    assert not keeps_facts(CHECKLIST, "Ravi, SBI-LN-2026-1 needs PAN, slip and statements.", "sms")  # link dropped
    assert keeps_facts(CHECKLIST, "Ravi, application SBI-LN-2026-1 needs three documents; the link is in your chat.",
                       "voice")  # voice never reads links out
    assert not keeps_facts("Loan of Rs 5,00,000 approved in principle", "Your loan is approved", "wa")


# ---------------------------------------------------------------- AI rewrite, checked
def test_the_ai_rewrite_is_used_when_it_keeps_the_facts(e):
    good = f"Hi Ravi 👋 Application *SBI-LN-2026-1*:\n• PAN\n• Salary slip\n• 3 months' statement\n{LINK}"
    llm = RewritingLLM(reply=good)
    style = ChannelStyle(e.eng, llm)
    assert run(style.render(CHECKLIST, "wa")) == good
    assert run(style.render(CHECKLIST, "wa")) == good and llm.calls == 1  # cached
    assert run(style.render("Thanks, got it.", "wa")) == "Thanks, got it." and llm.calls == 1  # short: rules only
    assert run(style.render(CHECKLIST, "wc")) == CHECKLIST and llm.calls == 1  # the web chat shows it as written


def test_a_rewrite_that_drops_a_fact_or_runs_long_falls_back_to_the_rules(e):
    style = ChannelStyle(e.eng, RewritingLLM(reply="Hi Ravi, please send your documents soon."))
    assert run(style.render(CHECKLIST, "wa")) == rules(CHECKLIST, "wa")
    long = CHECKLIST + " " + "Please hurry. " * 60
    style = ChannelStyle(e.eng, RewritingLLM(reply=long))
    assert run(style.render(CHECKLIST, "sms")) == rules(CHECKLIST, "sms", e.cfg.channels.style.limits["sms"])


def test_when_the_ai_fails_the_rules_are_used_and_it_is_not_asked_again_for_ten_minutes(e):
    clock = SimpleNamespace(t=1000.0)
    llm = RewritingLLM(fail=RuntimeError("credit balance exhausted"))
    style = ChannelStyle(e.eng, llm, clock=lambda: clock.t)
    assert run(style.render(CHECKLIST, "wa")) == rules(CHECKLIST, "wa") and llm.calls == 1
    run(style.render(CHECKLIST + " ", "wa"))
    assert llm.calls == 1  # resting
    clock.t += 601
    llm.fail, llm.reply = None, f"Ravi: SBI-LN-2026-1, PAN, slip, statement. {LINK}"
    assert run(style.render(CHECKLIST, "wa")) == llm.reply and llm.calls == 2


def test_the_dispatcher_shapes_customer_messages_for_their_channel_but_not_rm_alerts(e):
    wa, tg = Recorder("wa"), Recorder("tg")
    disp = Dispatcher(["tg:77"])
    disp.register(wa), disp.register(tg)
    disp.style = ChannelStyle(e.eng, e.llm).render  # FakeLLM.adapt tags the channel
    run(disp.deliver([Outbound("customer", CHECKLIST, "wa:9198"), Outbound("customer", "Got it.", "wa:9198"),
                      Outbound("rm", CHECKLIST, "wa:9198")]))
    assert wa.sent[0][1] == f"[WhatsApp] {CHECKLIST}" and wa.sent[1][1] == "Got it."
    assert tg.sent == [("77", CHECKLIST, True)]  # the RM gets it as written


# ---------------------------------------------------------------- channel picker
def _multi_channel_case(e):
    case = e.eng.create_linked_case("LEAD-P", "sample_personal_loan", "Ravi Kumar Sharma", {"employment_type": "salaried"})
    e.eng.bind(case.urid, "tg:1001", "Ravi")
    run(e.eng.on_choice("tg:1001", "consent:yes"))
    run(e.eng.on_text("tg:1001", "Ravi Kumar Sharma"))
    e.eng.bind(case.urid, "wa:919800000001", None)  # the same application, also open on WhatsApp
    return e.eng.store.get_case("tg:1001")


def _picker(e, llm=None):
    disp = Dispatcher()
    for p in ("tg", "wa"):
        disp.register(Recorder(p))
    return ChannelPicker(e.eng, disp, llm), disp


def test_reminders_go_where_the_customer_last_wrote_then_try_another_channel(e):
    case = _multi_channel_case(e)
    picker, _ = _picker(e)
    assert case.last_address == "wa:919800000001"
    assert run(picker(Outbound("customer", "Reminder", case.customer_id, kind="nudge"))) == "wa:919800000001"
    e.eng.store.update_case(case.customer_id, nudge_count=2)  # one reminder already went unanswered
    choice = run(picker(Outbound("customer", "Reminder", case.customer_id, kind="nudge")))
    assert choice == "tg:1001"
    log = [r["text"] for r in e.eng.store.timeline(case.customer_id) if r["kind"] == "channel"]
    assert log[-1] == "Reminder sent on Telegram: no reply to 1 reminder on WhatsApp, so trying Telegram"
    assert run(picker(Outbound("customer", "Hello", "tg:1001", kind="rm"))) == "wa:919800000001"  # RM: last used


def test_the_ai_picker_may_choose_only_a_listed_channel(e):
    case = _multi_channel_case(e)
    llm = RewritingLLM(pick={"channel": "sms:919800000001", "reason": "SMS is reliable"})
    picker, _ = _picker(e, llm)
    assert run(picker(Outbound("customer", "Reminder", case.customer_id, kind="nudge"))) == "wa:919800000001"
    ctx = llm.picks[0]
    assert {c["id"] for c in ctx["channels"]} == {"tg:1001", "wa:919800000001"} and ctx["rule_based_choice"]
    llm.pick = {"channel": "tg:1001", "reason": "The customer replied on Telegram in the mornings"}
    assert run(picker(Outbound("customer", "Reminder", case.customer_id, kind="nudge"))) == "tg:1001"
    log = [r["text"] for r in e.eng.store.timeline(case.customer_id) if r["kind"] == "channel"]
    assert log[-1] == "Reminder sent on Telegram: The customer replied on Telegram in the mornings"


def test_the_dispatcher_sends_reminders_where_the_picker_says(e):
    case = _multi_channel_case(e)
    picker, disp = _picker(e)
    disp.picker = picker
    disp.route = e.eng.reach
    e.eng.store.update_case(case.customer_id, nudge_count=2)
    run(disp.deliver([Outbound("customer", "Reminder", case.customer_id, kind="nudge"),
                      Outbound("customer", "A reply", case.customer_id)]))  # a reply is not re-routed by the picker
    assert [m[1] for m in disp.channels["tg"].sent] == ["Reminder"]
    assert [m[1] for m in disp.channels["wa"].sent] == ["A reply"]


# ---------------------------------------------------------------- questions around the documents
def _collecting(e):
    case = e.eng.create_linked_case("LEAD-D", "sample_personal_loan", "Ravi Kumar Sharma", {"employment_type": "salaried"})
    e.eng.bind(case.urid, "tg:1001", "Ravi")
    run(e.eng.on_choice("tg:1001", "consent:yes"))
    run(e.eng.on_text("tg:1001", "Ravi Kumar Sharma"))
    return "tg:1001"


def ask(e, chat, text):
    return [m for m in run(e.eng.on_text(chat, text))]


@pytest.mark.parametrize("question, expect", [
    ("Why do you need my PAN?", "KYC"),
    ("why is the salary slip required", "monthly income"),
    ("Why do you need these documents?", "Each document backs up one part"),
    ("Which format should I send it in?", "JPEG, PNG or PDF"),
    ("can i send a photo?", "JPEG, PNG or PDF"),
    ("How many months of bank statement do you need?", "last 3 months"),
    ("What should the salary slip show?", "employer name and net monthly income"),
    ("Is my data safe with you?", "never ask for OTPs"),
    ("What is still pending?", "PAN card"),
    ("What happens next?", "can't promise a decision"),
])
def test_questions_around_the_documents_are_answered_from_the_configuration(e, question, expect):
    chat = _collecting(e)
    out = ask(e, chat, question)
    assert expect in out[0].text, out[0].text
    assert e.llm.contexts == []  # no AI needed
    assert all(m.to == "customer" for m in out)


def test_no_salary_slip_brings_in_the_rm(e):
    chat = _collecting(e)
    out = ask(e, chat, "I don't have a salary slip")
    assert "can't change that myself" in out[0].text
    timeline = e.eng.store.timeline(chat)
    assert any(r["kind"] == "escalation" and "salary slip" in r["text"] for r in timeline)


def test_a_document_remark_during_a_form_question_is_answered_not_taken_as_the_answer(e):
    e.cfg.products["sample_personal_loan"].form_mode = "chat"
    chat = _collecting(e)
    assert "email address" in e.eng.store.timeline(chat)[-1]["text"]  # the form asks for the email first
    out = ask(e, chat, "I don't have a salary slip")
    assert "can't change that myself" in out[0].text and "email address" in out[-2].text + out[-1].text
    assert any(r["kind"] == "escalation" for r in e.eng.store.timeline(chat))
    assert not (e.eng.store.get_case(chat).form_data or {}).get("email")


def test_alternatives_from_the_configuration_are_offered(e):
    e.cfg.products["sample_personal_loan"].documents[1].alternatives = (
        "If you don't have a salary slip, a salary certificate on your employer's letterhead also works.")
    chat = _collecting(e)
    out = ask(e, chat, "I dont have a payslip")
    assert "salary certificate" in out[0].text and "bring in your relationship manager" in out[0].text
    assert not any(r["kind"] == "escalation" for r in e.eng.store.timeline(chat))


def test_asking_whether_something_else_will_do_is_answered_without_bringing_in_the_rm(e):
    chat = _collecting(e)  # the question from the live end-to-end run, word for word
    out = ask(e, chat, "Before that - why do you need 3 months of bank statements? Is a passbook photo ok instead?")
    reply = out[0].text
    assert "income credits" in reply  # the "why" it also asked
    assert "only accept the bank statement itself, covering the last 3 months" in reply
    assert "tell me and I'll bring in your relationship manager" in reply
    case = e.eng.store.get_case(chat)
    assert case.stage != "needs_rm" and not case.rm_reasons
    assert not any(r["kind"] == "escalation" for r in e.eng.store.timeline(chat))
    assert e.llm.contexts == []


@pytest.mark.parametrize("question", ["Can I send my passbook instead of the bank statement?",
                                      "Is there an alternative to the salary slip?",
                                      "Can I give a salary certificate in place of the payslip?"])
def test_questions_about_alternatives_are_answered_not_escalated(e, question):
    chat = _collecting(e)
    out = ask(e, chat, question)
    assert "I can only accept the" in out[0].text and "itself" in out[0].text
    assert not e.eng.store.get_case(chat).rm_reasons


def test_saying_a_document_cannot_be_had_still_brings_in_the_rm_even_with_a_question(e):
    chat = _collecting(e)
    out = ask(e, chat, "I don't have a salary slip, can I send something else instead?")
    assert "can't change that myself" in out[0].text
    assert any(r["kind"] == "escalation" and "salary slip" in r["text"] for r in e.eng.store.timeline(chat))


def test_configured_alternatives_answer_the_instead_question(e):
    e.cfg.products["sample_personal_loan"].documents[1].alternatives = (
        "If you don't have a salary slip, a salary certificate on your employer's letterhead also works.")
    chat = _collecting(e)
    out = ask(e, chat, "Can I send something else instead of the payslip?")
    assert "salary certificate" in out[0].text
    assert not e.eng.store.get_case(chat).rm_reasons


@pytest.mark.parametrize("question", ["What is the interest rate?", "Why is it taking so long?",
                                      "How long is the tenure?", "I want to talk to my manager about the PAN"])
def test_other_questions_still_go_to_the_ai_with_the_document_guide(e, question):
    chat = _collecting(e)
    out = ask(e, chat, question)
    assert out[0].text == "(reply)"
    guide = e.llm.contexts[-1]["documents_guide"]
    assert [g["document"] for g in guide] == ["PAN card", "Latest salary slip", "Bank statement, last 3 months"]
    assert "KYC" in guide[0]["why"] and "3 months" in guide[2]["must_show"]


def test_a_question_instead_of_a_form_answer_is_answered_from_the_guide_too(e):
    e.cfg.products["sample_personal_loan"].form_mode = "chat"
    case = e.eng.create_linked_case("LEAD-F", "sample_personal_loan", "Ravi Kumar Sharma", {"employment_type": "salaried"})
    e.eng.bind(case.urid, "tg:1001", "Ravi")
    run(e.eng.on_choice("tg:1001", "consent:yes"))
    run(e.eng.on_text("tg:1001", "Ravi Kumar Sharma"))
    assert e.eng.store.get_case("tg:1001").state == "form"  # a chat question is waiting for an answer
    out = ask(e, "tg:1001", "Why do you need my PAN?")
    assert "KYC" in out[0].text and e.llm.contexts == []


def test_spoken_replies_use_the_voice_form():
    from tests.test_webchat import H, FakeSpeech, linked_case, make
    speech = FakeSpeech()
    client, eng, _ = make(speech)
    client.app.state.chat.style = ChannelStyle(eng).render
    _, token = linked_case(eng, {"employment_type": "salaried"})
    s = client.post("/chat/api/session", json={"token": token}, headers=H).json()
    s = client.post("/chat/api/choice", json={"value": "consent:yes"}, headers=H).json()
    s = client.post("/chat/api/text", json={"text": "Ravi Kumar Sharma"}, headers=H).json()
    checklist = next(m for m in reversed(s["messages"]) if m["from"] != "customer" and "PAN card" in m["text"])
    assert "\n- " in checklist["text"]
    assert client.get(f"/chat/api/speak?id={checklist['id']}", headers=H).status_code == 200
    spoken = speech.calls[-1][1]
    assert "\n" not in spoken and "- " not in spoken and "PAN card" in spoken
