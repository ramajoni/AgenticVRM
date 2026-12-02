"""The integration API's documentation: overview, tags, and the calls the Virtual RM makes to your receiving system.

Served as OpenAPI at /openapi.json, readable at /docs (try it out) and /redoc. Only what another system integrates with
is listed: the case API, the inbound webhooks, the receiving-system contract and health. The console's and the
customer chat page's own endpoints are internal and left out.
"""
from __future__ import annotations

from typing import Any

from fastapi import FastAPI, Header
from pydantic import BaseModel, Field

VERSION = "0.1.0"
DESCRIPTION = """
The Virtual RM collects a loan applicant's documents in conversation (web chat, Telegram, WhatsApp, SMS, email and
voice calls), checks them against the product's rules, and delivers a validated package to your receiving system.

### Integration in three steps
1. **Open a case**: `POST /cases` when a loan application needs documents. You get a URID and the customer's chat
   link, which stays the same every time for this loan. The customer is welcomed on the configured channels.
2. **Follow progress**: `GET /cases/{urid}` shows what is outstanding, each document's status, points for the RM and
   the delivery state.
3. **Receive the package**: when every requirement is met, the Virtual RM sends the package to your receiving system
   (see **Webhooks → delivery-package** below). It counts as delivered only when you answer with an `ack_id`.

### Who can talk to whom
- **Customer ↔ Virtual RM**: any channel (web chat, Telegram, WhatsApp, SMS, email, voice).
- **Virtual RM → customer and RM**: welcome, reminders and calls; handoffs to the RM carry a brief.
- **RM ↔ customer**: the RM takes over the conversation in the console; the Virtual RM pauses until it is handed back.
- **Bot ↔ Virtual RM**: another bot speaks for the customer through **Agents (bot to bot)**: the REST agent API, or
  the open **A2A 1.0** protocol (Agent Card at `/.well-known/agent-card.json`, JSON-RPC at `/a2a/v1`). The Virtual
  RM in turn drives the Sarvam calling agent for voice calls.

### Conventions
- **Authentication**: the `X-Api-Key` header on every call (use *Authorize* to try calls here).
- **Safe retries**: creating a case again with the same `crm_ref` or `application_no` returns the same case and link.
  Deliveries carry an `Idempotency-Key`, so a package you already stored can be acknowledged again, not duplicated.
- **Errors**: JSON `{"detail": "..."}` with the HTTP status (401, 404, 409, 422, 502, 503).
- **Times**: ISO 8601. **Ids**: the URID identifies a case; it never authorises anything.
"""
TAGS = [
    {"name": "Cases", "description": "For the CRM or loan origination system: open one case per loan, follow its "
                                     "progress, resend the link, trigger delivery."},
    {"name": "Agents (bot to bot)", "description": "For another bot or AI agent (the lender's app assistant, a "
                                                   "partner's chatbot, a customer's assistant) to hold the conversation "
                                                   "for a customer: opened with the application's link token, "
                                                   "authenticated with an agent key, protected against bot loops."},
    {"name": "Inbound webhooks", "description": "Events from providers (EspoCRM, Sarvam calls, WhatsApp, Telegram). "
                                                "Each is verified with its own signature or secret."},
    {"name": "Receiving system", "description": "What your receiving system implements: see **Webhooks** below."},
    {"name": "Mock receiving system (PoC)", "description": "A stand-in for your receiving system, for demos and "
                                                           "tests: same contract, switchable failure modes."},
    {"name": "Health", "description": "Liveness and what is switched on."},
]


class PackageProduct(BaseModel):
    id: str = Field(examples=["sample_personal_loan"])
    name: str = Field(examples=["Sample Personal Loan"])


class PackageDocument(BaseModel):
    requirement_id: str | None = Field(description="The document requirement it satisfies.", examples=["pan"])
    requirement: str | None = Field(examples=["PAN card"])
    status: str = Field(description="accepted, or flagged (accepted after the RM reviewed a point).")
    document_type: str | None = Field(examples=["pan_card"])
    fields: dict[str, Any] = Field(description="What was read from the document.",
                                   examples=[{"full_name": "RAVI KUMAR SHARMA", "pan_number": "ABCDE1234F",
                                              "date_of_birth": "1990-04-12"}])
    notes: list[str] = Field(description="Validation notes.")


class PackageValidation(BaseModel):
    requirements: list[str] = Field(description="Every document this applicant needed.")
    all_requirements_met: bool
    flags_reviewed_by_rm: list[str]


class PackageConsent(BaseModel):
    given_at: str | None = Field(description="ISO 8601 time the customer agreed.")
    record: str | None = Field(description="The consent record, with the wording version agreed to.")


class DeliveryPackage(BaseModel):
    urid: str = Field(examples=["VRM261201-AB12CD"])
    crm_reference: str | None = Field(examples=["LEAD-10293"])
    product: PackageProduct
    config_version: str = Field(description="The rules this case was checked against.")
    applicant: dict[str, Any] = Field(examples=[{"name": "Ravi Kumar Sharma", "employment_type": "salaried"}])
    application_form: dict[str, Any] = Field(description="Answers to the application questions.")
    documents: list[PackageDocument]
    validation_summary: PackageValidation
    consent: PackageConsent


class Ack(BaseModel):
    ack_id: str = Field(description="Your acknowledgement id. Without it, the package is not treated as delivered.",
                        examples=["ACK-9F2C1A7B"])
    received_at: str | None = None


def document_outbound(app: FastAPI) -> None:
    """The calls the Virtual RM makes to your receiving system, listed under Webhooks."""

    @app.webhooks.post("delivery-package", tags=["Receiving system"], status_code=201, response_model=Ack,
                       summary="We send you a case's package",
                       responses={422: {"description": "Refused (schema or business check): not retried; the RM "
                                                       "is alerted."},
                                  503: {"description": "Temporarily unavailable: retried with backoff."}})
    def delivery_package(body: DeliveryPackage,
                         x_api_key: str = Header(description="Your key for us (destination.api_key_env); the header "
                                                             "name is destination.auth_header."),
                         idempotency_key: str = Header(description="Unique per package version. Store it; answer a "
                                                                   "repeat with the same ack_id.")) -> Ack:
        """`POST` to your URL (`destination.url`, or `DESTINATION_URL`) once every requirement is met.

        - Answer **2xx with an `ack_id`** to confirm. A 2xx without one is not a delivery.
        - **5xx, 408, 425 and 429** are retried (`destination.max_attempts`, every `retry_seconds`).
        - Any other **4xx** is final: the case goes to the RM.
        - If our request times out, we do not resend blindly: we first ask whether you received it
          (*delivery-check*), so a package is never stored twice.

        The PoC package carries the data read from each document, not the document files.
        """

    @app.webhooks.get("delivery-check", tags=["Receiving system"], response_model=Ack,
                      summary="We ask whether a package arrived",
                      responses={404: {"description": "Not received: we send it again."}})
    def delivery_check(x_api_key: str = Header(description="Your key for us, as above.")) -> Ack:
        """`GET {your URL}/{Idempotency-Key}` after a send timed out. Answer 200 with the `ack_id` if you stored it,
        404 if not. Anything else: we ask again later."""
