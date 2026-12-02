"""Fill a demo database by replaying an overnight of customer journeys through the real engine.

    python scripts/seed_demo.py demo.db
    CONSOLE_KEY=demo VRM_DB=demo.db PUBLIC_BASE_URL=http://localhost:8000 FORM_SECRET=demo python main.py

The AI is replaced by a scripted stand-in, so no API key is needed. Every rule, escalation and
nudge is decided by the real engine.
"""
import asyncio
import sys
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from vrm.core.config import load_config  # noqa: E402
from vrm.core.engine import Engine  # noqa: E402
from vrm.core.llm import CustomerTurn, ExtractedDocument  # noqa: E402
from vrm.core.store import Store  # noqa: E402

BLANK = dict(readable=True, quality_issues=[], full_name=None, date_of_birth=None, pan_number=None, id_number=None,
             address=None, expiry_date=None, employer_name=None, net_monthly_income=None, statement_months=[],
             business_name=None, gst_number=None)


def doc(**kw):
    return ExtractedDocument(**(BLANK | kw))


class ScriptedLLM:
    def __init__(self):
        self.docs = []

    async def extract_document(self, data, media_type, expected):
        return self.docs.pop(0)

    async def converse(self, context, history, text):
        t = text.lower()
        if "rbi" in t or "genuine" in t:
            return CustomerTurn(reply="Northstar Finance is a registered NBFC. I've asked Anjali to call you to confirm "
                                      "anything you'd like to check.", wants_human=True,
                                human_reason="Asked twice whether the lender is RBI-registered. A personal call will settle it.")
        if "other bank" in t or "offer" in t:
            return CustomerTurn(reply="I understand. Anjali will call you to talk through your options.", wants_human=True,
                                human_reason="Comparing a rival offer; asked about rate and processing fee.")
        if "fee" in t:
            return CustomerTurn(reply="The processing fee is up to 2% of the loan amount plus GST. The exact figure is "
                                      "set by the credit team.", wants_human=False, human_reason=None)
        return CustomerTurn(reply="Happy to help. The next step is your PAN card, a clear photo is fine.",
                            wants_human=False, human_reason=None)

    async def nudge(self, context):
        return (f"Hi {context.get('customer_name') or 'there'}, you're one step away. Only your "
                f"{', '.join(context.get('documents_pending', [])[:2])} is pending. A photo here takes a minute.")


def months(now, n, skip=0):
    out, y, m = [], now.year, now.month
    for _ in range(n + skip):
        m -= 1
        if m == 0:
            y, m = y - 1, 12
        out.append(f"{y:04d}-{m:02d}")
    return sorted(out[skip:])


async def main(db_path: str) -> None:
    Path(db_path).unlink(missing_ok=True)
    cfg = load_config("config/northstar_finance.yaml")
    cfg.nudge.allowed_hours = (0, 24)
    tz = ZoneInfo(cfg.client.timezone)
    real_now = datetime.now(tz)
    clock = {"t": real_now - timedelta(hours=15)}
    llm = ScriptedLLM()
    eng = Engine(cfg, Store(db_path), llm, clock=lambda: clock["t"], form_url=lambda cid: "https://forms.example/x")

    def at(hours_ago):
        clock["t"] = real_now - timedelta(hours=hours_ago)

    async def begin(cid, name, product, h):
        at(h)
        await eng.on_start(cid, name.split()[0])
        await eng.on_choice(cid, product)
        await eng.on_text(cid, name)

    async def upload(cid, d, h):
        at(h)
        llm.docs.append(d)
        await eng.on_file(cid, b"x", "image/jpeg", "upload.jpg")

    async def form(cid, h, **values):
        at(h)
        await eng.submit_form(cid, values)

    pan = lambda n, p, dob="1991-03-02": doc(document_type="pan_card", full_name=n, pan_number=p, date_of_birth=dob)
    aad = lambda n: doc(document_type="aadhaar", full_name=n, address="Bengaluru, Karnataka")
    slip = lambda n, inc: doc(document_type="salary_slip", full_name=n, employer_name="Infosys", net_monthly_income=inc)
    stmt = lambda n, k=6: doc(document_type="bank_statement", full_name=n, statement_months=months(clock["t"], k))
    base = dict(email="customer@example.com", employer_name="Infosys", loan_amount=300000.0, tenure_months="36",
                current_address="Bengaluru", consent=True)

    # Priya - PAN copy pending for days; uploads at 9:10 pm, everything done -> moved to credit
    await begin("wa:919800000011", "Priya Sharma", "personal_loan", 14)
    await form("wa:919800000011", 13.8, full_name="Priya Sharma", date_of_birth="1991-03-02", pan_number="BKLPS4821K",
               monthly_income=78000.0, **base)
    await upload("wa:919800000011", aad("Priya Sharma"), 13.5)
    await upload("wa:919800000011", slip("Priya Sharma", 78500), 13.4)
    await upload("wa:919800000011", stmt("Priya Sharma"), 13.3)
    await upload("wa:919800000011", doc(document_type="pan_card", readable=False,
                                        quality_issues=["glare covers the PAN number"]), 11.9)
    await upload("wa:919800000011", pan("PRIYA SHARMA", "BKLPS4821K"), 11.8)

    # Imran - business loan, statement in two parts, arrives by email at 11:25 pm -> moved to credit
    await begin("em:imran.ali@example.com", "Imran Ali", "business_loan", 12)
    await upload("em:imran.ali@example.com", pan("IMRAN ALI", "AQZPA7311M", "1984-07-19"), 11.9)
    await upload("em:imran.ali@example.com", doc(document_type="gst_certificate", business_name="Ali Traders",
                                                 gst_number="29AQZPA7311M1Z6"), 11.8)
    await form("em:imran.ali@example.com", 11.7, full_name="Imran Ali", date_of_birth="1984-07-19",
               pan_number="AQZPA7311M", business_name="Ali Traders", gst_number="29AQZPA7311M1Z6",
               business_type="Proprietorship", annual_turnover=8400000.0, loan_amount=1500000.0,
               phone="9800000012", consent=True)
    await upload("em:imran.ali@example.com", doc(document_type="bank_statement", full_name="ALI TRADERS",
                                                 statement_months=months(clock["t"], 6, skip=6)), 10.2)
    await upload("em:imran.ali@example.com", doc(document_type="bank_statement", full_name="ALI TRADERS",
                                                 statement_months=months(clock["t"], 6)), 9.6)

    # Neha - income on the form does not match the salary slip -> needs RM
    await begin("tg:500000013", "Neha Patil", "personal_loan", 10)
    await form("tg:500000013", 9.9, full_name="Neha Patil", date_of_birth="1993-11-23", pan_number="CRTPP9182L",
               monthly_income=95000.0, **base)
    for d, h in [(pan("NEHA PATIL", "CRTPP9182L", "1993-11-23"), 9.8), (aad("Neha Patil"), 9.7),
                 (slip("Neha Patil", 61000), 9.6), (stmt("Neha Patil"), 9.5)]:
        await upload("tg:500000013", d, h)

    # Vikram - asks twice whether the lender is genuine -> trust escalation
    await begin("wa:919800000014", "Vikram Mehta", "personal_loan", 8)
    at(7.9); await eng.on_text("wa:919800000014", "Is this company genuine?")
    at(7.5); await eng.on_text("wa:919800000014", "Are you RBI registered? I need to be sure before sending PAN")

    # Arjun - comparing a rival offer -> escalation
    await begin("wa:919800000015", "Arjun Thomas", "personal_loan", 6)
    at(5.8); await eng.on_text("wa:919800000015", "What is the processing fee?")
    at(5.5); await eng.on_text("wa:919800000015", "Other bank offered me 11% with no fee, can you match that offer?")
    await upload("wa:919800000015", pan("ARJUN THOMAS", "DFRPT2290Q", "1990-01-14"), 5.4)

    # Kavya - went quiet; nudged until escalated
    await begin("wa:919800000016", "Kavya Desai", "personal_loan", 16)
    await upload("wa:919800000016", pan("KAVYA DESAI", "EHJPD6624R", "1995-05-30"), 15.9)
    for h in (14.5, 12.5, 10.5, 8.5):
        at(h); await eng.due_nudges()

    # Rohit - signed up, never started; a nudge brings him back, now mid-collection
    await begin("tg:500000017", "Rohit Kumar", "personal_loan", 9)
    at(7.8); await eng.due_nudges()
    at(1.2); await eng.on_text("tg:500000017", "Sorry, was travelling. What do I need to send?")
    await upload("tg:500000017", pan("ROHIT KUMAR", "GHTPK1180B", "1992-08-08"), 1.0)
    await upload("tg:500000017", doc(document_type="bank_statement", full_name="ROHIT KUMAR",
                                     statement_months=months(clock["t"], 3)), 0.6)

    # Sunita - collecting, sent an expired passport
    await begin("em:sunita.r@example.com", "Sunita Rao", "personal_loan", 3)
    await upload("em:sunita.r@example.com", pan("SUNITA RAO", "JKLPR5521C", "1988-12-01"), 2.8)
    await upload("em:sunita.r@example.com", doc(document_type="passport", full_name="Sunita Rao",
                                                address="Pune", expiry_date="2024-02-10"), 2.5)

    # A brand-new lead that has not chosen a product yet
    at(0.2); await eng.on_start("wa:919800000018", "Meera")

    print(eng.briefing())


if __name__ == "__main__":
    asyncio.run(main(sys.argv[1] if len(sys.argv) > 1 else "demo.db"))
