"""Shared test doubles: a stubbed AI and sample extracted documents."""
from vrm.core.llm import CustomerTurn, ExtractedDocument

BLANK = dict(readable=True, quality_issues=[], full_name=None, date_of_birth=None, pan_number=None,
             id_number=None, address=None, expiry_date=None, employer_name=None, net_monthly_income=None,
             statement_months=[], business_name=None, gst_number=None)


def doc(**kw):
    return ExtractedDocument(**(BLANK | kw))


PAN = doc(document_type="pan_card", full_name="RAVI KUMAR SHARMA", pan_number="ABCDE1234F", date_of_birth="1990-04-12")
AADHAAR = doc(document_type="aadhaar", full_name="Ravi Kumar Sharma", address="12 MG Road, Bengaluru")
SLIP = doc(document_type="salary_slip", full_name="Ravi K Sharma", employer_name="Acme", net_monthly_income=62000)
STMT_A = doc(document_type="bank_statement", full_name="RAVI KUMAR SHARMA",
             statement_months=["2026-05", "2026-06", "2026-07"])
STMT_B = doc(document_type="bank_statement", full_name="RAVI KUMAR SHARMA",
             statement_months=["2026-08", "2026-09", "2026-10"])


class FakeLLM:
    def __init__(self):
        self.docs, self.wants_human = [], False
        self.contexts = []  # every context passed to converse(), for assertions

    async def extract_document(self, data, media_type, expected):
        return self.docs.pop(0)

    async def converse(self, context, history, text):
        self.contexts.append(context)
        return CustomerTurn(reply="(reply)", wants_human=self.wants_human,
                            human_reason="Asked about interest rate" if self.wants_human else None)

    async def nudge(self, context):
        return f"Nudge: still need {', '.join(context['documents_pending'])}"

    async def adapt(self, text, channel, guide):
        return f"[{channel}] {text}"

    async def pick_channel(self, context):
        return {}


class FakeMail:
    """Stands in for the email channel's send_link (Amazon SES); `fail` makes it raise."""

    def __init__(self, fail=None):
        self.sent, self.fail = [], fail

    async def send_link(self, to, subject, text, link, *, button):
        if self.fail:
            raise self.fail
        self.sent.append((to, subject, text, link, button))
