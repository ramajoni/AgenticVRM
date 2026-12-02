"""End-to-end engine tests with a stubbed AI (no network)."""
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from vrm.core.config import load_config
from vrm.core.engine import Engine
from tests.helpers import AADHAAR, PAN, SLIP, STMT_A, STMT_B, FakeLLM, doc
from vrm.core.store import Store
from vrm.core.validation import name_similarity

TZ = ZoneInfo("Asia/Kolkata")


@pytest.fixture
def setup():
    cfg = load_config("config/northstar_finance.yaml")
    clock = {"now": datetime(2026, 11, 27, 10, 0, tzinfo=TZ)}
    llm = FakeLLM()
    eng = Engine(cfg, Store(":memory:"), llm, clock=lambda: clock["now"])
    return eng, llm, clock


async def onboard(eng, name="Ravi Kumar Sharma"):
    await eng.on_start("c1", "Ravi")
    await eng.on_choice("c1", "personal_loan")
    return await eng.on_text("c1", name)


async def upload(eng, llm, d):
    llm.docs.append(d)
    return await eng.on_file("c1", b"x", "image/jpeg")


async def test_happy_path_moves_to_credit(setup):
    eng, llm, _ = setup
    out = await onboard(eng)
    assert "PAN card" in out[0].text
    for d in (PAN, AADHAAR, SLIP, STMT_A):
        await upload(eng, llm, d)
    out = await upload(eng, llm, STMT_B)  # months merge across two uploads
    assert any(m.to == "rm" and "Moved to credit" in m.text for m in out)
    assert eng.store.get_case("c1").stage == "complete"


async def test_partial_statement_asks_for_missing_months(setup):
    eng, llm, _ = setup
    await onboard(eng)
    out = await upload(eng, llm, STMT_A)
    assert "Aug 2026" in out[0].text and "Oct 2026" in out[0].text


async def test_wrong_and_unreadable_documents_rejected_then_escalated(setup):
    eng, llm, _ = setup
    await onboard(eng)
    out = await upload(eng, llm, doc(document_type="gst_certificate", business_name="X", gst_number="29ABCDE1234F1Z5"))
    assert "isn't on the list" in out[0].text
    blurry = doc(document_type="pan_card", readable=False, quality_issues=["glare over the number"])
    for _ in range(2):
        out = await upload(eng, llm, blurry)
        assert "glare" in out[0].text and len(out) == 1
    out = await upload(eng, llm, blurry)  # third failure escalates
    assert any(m.to == "rm" for m in out)
    assert eng.store.get_case("c1").stage == "needs_rm"


async def test_bad_pan_and_expired_id(setup):
    eng, llm, _ = setup
    await onboard(eng)
    out = await upload(eng, llm, PAN.model_copy(update={"pan_number": "ABC123"}))
    assert "PAN number" in out[0].text
    out = await upload(eng, llm, doc(document_type="passport", full_name="Ravi Kumar Sharma",
                                     address="Bengaluru", expiry_date="2025-01-01"))
    assert "expired" in out[0].text


async def test_name_mismatch_and_low_income_go_to_rm_not_customer(setup):
    eng, llm, _ = setup
    await onboard(eng)
    await upload(eng, llm, PAN)
    await upload(eng, llm, AADHAAR.model_copy(update={"full_name": "Suresh Patel"}))
    await upload(eng, llm, SLIP.model_copy(update={"net_monthly_income": 18000}))
    await upload(eng, llm, STMT_A)
    out = await upload(eng, llm, STMT_B)
    customer_text = " ".join(m.text for m in out if m.to == "customer")
    assert "Suresh" not in customer_text and "income" not in customer_text.lower()
    case = eng.store.get_case("c1")
    assert case.stage == "needs_rm"
    assert any("Suresh Patel" in r for r in case.rm_reasons)
    assert any("18,000" in r for r in case.rm_reasons)
    assert "Suresh Patel" in eng.briefing()


async def test_nudges_respect_idle_time_hours_and_escalate(setup):
    eng, llm, clock = setup
    await onboard(eng)
    assert await eng.due_nudges() == []                     # not idle yet
    for i in range(3):
        clock["now"] += timedelta(minutes=61)
        out = await eng.due_nudges()
        assert out and out[0].text.startswith("Nudge") and "PAN card" in out[0].text
    clock["now"] += timedelta(minutes=61)
    out = await eng.due_nudges()                            # 4th check: escalate instead
    assert out[0].to == "rm" and "No response" in out[0].text
    clock["now"] = clock["now"].replace(hour=23)
    assert await eng.due_nudges() == []                     # outside allowed hours


async def test_customer_reply_resets_nudges_and_human_request_escalates(setup):
    eng, llm, clock = setup
    await onboard(eng)
    clock["now"] += timedelta(minutes=61)
    await eng.due_nudges()
    llm.wants_human = True
    out = await eng.on_text("c1", "what is the interest rate?")
    assert eng.store.get_case("c1").nudge_count == 0
    assert any(m.to == "rm" and "interest rate" in m.text for m in out)


def test_name_similarity_tolerates_initials_and_order():
    assert name_similarity("RAVI KUMAR SHARMA", "Ravi K Sharma") >= 0.8
    assert name_similarity("Sharma Ravi Kumar", "Ravi Kumar Sharma") >= 0.8
    assert name_similarity("Mr. Ravi Sharma", "Ravi Kumar Sharma") >= 0.8
    assert name_similarity("Suresh Patel", "Ravi Kumar Sharma") < 0.8
