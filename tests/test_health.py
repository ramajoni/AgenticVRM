"""Live service status: each check tells live, not live (with the reason) and not set up apart - no network."""
import asyncio
from types import SimpleNamespace

import httpx

from tests.helpers import FakeLLM
from vrm.console import health
from vrm.console.health import DOWN, LIVE, OFF, openai_reason, ServiceStatus
from vrm.core.config import load_config
from vrm.core.engine import Engine
from vrm.core.store import Store


def run(coro):
    return asyncio.run(coro)


def engine(llm=None):
    return Engine(load_config("config/sbi_securities_poc.yaml"), Store(":memory:"), llm or FakeLLM())


class AgentsLLM:  # the live check calls ping(), as on vrm.core.llm.AgentsLLM
    def __init__(self, fail=None):
        self.model, self.fail = "gpt-5.5", fail

    async def ping(self):
        if self.fail:
            raise self.fail


class QuotaError(Exception):
    status_code = 429


def http(status):
    return httpx.AsyncClient(transport=httpx.MockTransport(lambda req: httpx.Response(status, json={})))


def test_ai_live_no_credits_and_not_set_up():
    live = run(ServiceStatus(engine(AgentsLLM())).ai())
    assert live["status"] == LIVE and live["name"] == "OpenAI Agents SDK (gpt-5.5)"
    down = run(ServiceStatus(engine(AgentsLLM(QuotaError("Error code: 429 - {'code': 'insufficient_quota'}")))).ai())
    assert down["status"] == DOWN and down["detail"].startswith("No credits")
    assert run(ServiceStatus(engine()).ai())["status"] == OFF  # a provider without a live check (the test fake)
    assert openai_reason(type("E", (Exception,), {"status_code": 401})("bad key")) == "The API key was rejected."
    exhausted = type("RateLimitError", (Exception,), {"status_code": 429, "code": "credit_balance_exhausted",
                                                      "body": {"type": "insufficient_quota",
                                                               "message": "You have no credits remaining."}})("429")
    assert openai_reason(exhausted).startswith("No credits")  # the exact shape OpenAI returns today


def test_sarvam_speech_credits_and_the_calling_agent():
    speech = lambda status: SimpleNamespace(http=http(status), api_key="k")  # noqa: E731
    assert run(ServiceStatus(engine(), speech=speech(200)).sarvam_speech())["status"] == LIVE
    no_credit = run(ServiceStatus(engine(), speech=speech(402)).sarvam_speech())
    assert no_credit["status"] == DOWN and "No credits" in no_credit["detail"]
    assert run(ServiceStatus(engine()).sarvam_speech())["status"] == OFF
    voice = SimpleNamespace(http=http(200), analytics="https://apps.sarvam.ai/x", api_key="k", app_id="agent-1",
                            connection_id="conn", agent_phone_number="+918000000000")
    ok = run(ServiceStatus(engine(), voice=voice).sarvam_voice())
    assert ok["status"] == LIVE and "+918000000000" in ok["detail"]
    rejected = run(ServiceStatus(engine(), voice=SimpleNamespace(**{**voice.__dict__, "http": http(401)})).sarvam_voice())
    assert rejected["status"] == DOWN and "rejected" in rejected["detail"]


def test_email_shows_a_refused_sender_and_results_are_cached(monkeypatch):
    class SMTP:
        def __init__(self, *a, **k): pass
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def starttls(self): pass
        def login(self, user, password): pass
    monkeypatch.setattr(health.smtplib, "SMTP", SMTP)
    eng = engine()
    mail = SimpleNamespace(smtp_host="email-smtp.ap-south-1.amazonaws.com", smtp_port=587, smtp_user="u",
                           smtp_password="p", address="vrm@example.com")
    status = ServiceStatus(eng, email=mail)
    assert run(status.email_ses())["status"] == LIVE
    case = eng.create_linked_case("L-1", "sample_personal_loan", "Asha", {})
    eng.store.log(case.customer_id, "system", "email", "Could not email the chat link to a@b.com: 554 Message rejected: "
                  "Email address is not verified.", eng.clock())
    refused = run(status.email_ses())
    assert refused["status"] == DOWN and "not verified" in refused["detail"]

    calls = []

    async def counted():
        calls.append(1)
        return {"id": "ai", "status": LIVE}
    status.ai = counted
    first = run(status.results())
    run(status.results())
    assert len(calls) == 1 and {s["id"] for s in first["services"]} == {"ai", "speech", "voice", "telegram", "whatsapp", "sms", "email", "crm"}
    run(status.results(refresh=True))
    assert len(calls) == 2
