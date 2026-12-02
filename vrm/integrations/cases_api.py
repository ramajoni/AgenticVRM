"""Case API for the CRM (or any system of record): create a case, read its status, trigger delivery.

  POST /cases                  create from a CRM reference, product and customer; returns the URID and the
                               customer's signed links (the same every time). Repeating the same CRM reference
                               or loan application number returns the same open case: one loan, one chat.
  GET  /cases/{urid}           status, outstanding requirements, validation summary, delivery state
  POST /cases/{urid}/deliver   deliver now (only when the case is ready)
  POST /cases/{urid}/email-link  (re)send the welcome and chat link to the customer's email

Every call needs X-Api-Key = CASE_API_KEY. The URID identifies a case; it never authorises anything.
"""
from __future__ import annotations

import hmac
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Response, Security
from fastapi.security import APIKeyHeader
from pydantic import BaseModel, ConfigDict, Field

from vrm.core import links
from vrm.core.engine import Engine
from vrm.core.store import Case


API_KEY_HEADER = APIKeyHeader(name="X-Api-Key", auto_error=False, scheme_name="CaseApiKey",
                              description="The case API key (CASE_API_KEY), agreed out of band.")


class CustomerIn(BaseModel):
    name: str | None = Field(None, description="The customer's full name.", examples=["Ravi Kumar Sharma"])
    phone: str | None = Field(None, description="Mobile number. A 10-digit Indian number gets +91.",
                              examples=["+919800000001"])
    email: str | None = Field(None, description="Where the welcome and the chat link are emailed.",
                              examples=["ravi.sharma@example.com"])


class CaseIn(BaseModel):
    model_config = ConfigDict(json_schema_extra={"examples": [{
        "crm_ref": "LEAD-10293", "application_no": "SBI-LN-2026-0042", "product_id": "sample_personal_loan",
        "customer": {"name": "Ravi Kumar Sharma", "phone": "9800000001", "email": "ravi.sharma@example.com"},
        "profile": {"employment_type": "salaried"}}]})

    crm_ref: str = Field(min_length=1, max_length=100,
                         description="Your record id (lead, opportunity). Sending it again returns the same open case.")
    product_id: str = Field(description="A product id from the published configuration.",
                            examples=["sample_personal_loan"])
    customer: CustomerIn = Field(default_factory=CustomerIn)
    profile: dict[str, str] = Field(default_factory=dict, description=(
        "Applicant facts you already know, keyed by the product's applicant fields (for example employment_type). "
        "They decide which documents apply and are never asked again."))
    application_no: str | None = Field(default=None, max_length=60, description=(
        "The lender's loan application number. One loan, one case: sending it again returns the same open case. "
        "Quoted to the customer in the welcome."))


class ProductOut(BaseModel):
    id: str
    name: str


class RequirementOut(BaseModel):
    id: str = Field(examples=["salary_slip"])
    name: str = Field(examples=["Latest salary slip"])
    status: str = Field(description=(
        "pending (not received yet), accepted, flagged (accepted with a point for the RM to review), partial "
        "(for example some statement months), rejected (the last attempt failed; the customer is asked again) or met."))


class ValidationSummaryOut(BaseModel):
    flags: list[str] = Field(description="Points the RM was asked to review.")
    rejected_attempts: int = Field(description="Documents refused so far (unreadable, wrong type, name mismatch...).")


class DeliveryOut(BaseModel):
    status: str = Field(description="not_started, pending (will retry), unknown (sent, awaiting confirmation), "
                                    "acknowledged or failed (refused; the RM is alerted).")
    attempts: int | None = None
    ack_id: str | None = Field(None, description="The receiving system's acknowledgement id.")
    last_error: str | None = None
    idempotency_key: str | None = None
    updated_at: str | None = None
    destination: str | None = None


class CaseStatus(BaseModel):
    urid: str = Field(description="The case's unique reference id.", examples=["VRM261201-AB12CD"])
    crm_ref: str | None
    application_no: str | None
    status: str = Field(description="new, collecting, needs_rm (waiting for the RM), ready (all documents in), "
                                    "delivered, complete or closed.")
    step: str = Field(description="Where the conversation is (consent, ask_name, form, collecting...). Informational.")
    bound: bool = Field(description="The customer has opened their link.")
    channel: str | None = Field(description="The channel the link was first opened on: wc (web chat), tg, wa...")
    has_phone: bool
    has_email: bool
    product: ProductOut | None
    config_version: str | None = Field(description="The configuration version this case is pinned to.")
    applicant: dict[str, Any] = Field(description="Applicant facts known so far, from you or the conversation.")
    consent_given_at: str | None = Field(description="ISO 8601 time the customer agreed to be contacted here.")
    opted_out: bool = Field(description="The customer sent STOP.")
    requirements: list[RequirementOut]
    outstanding: list[str] = Field(description="What is still needed, in plain words.")
    validation_summary: ValidationSummaryOut
    delivery: DeliveryOut | None
    delivered_at: str | None


class CaseLinks(BaseModel):
    web: str | None = Field(None, description="The customer's web chat link. The same every time for this loan.")
    telegram: str | None = Field(None, description="The same conversation on Telegram.")
    primary: str | None = Field(None, description="The link to send the customer (the configured channel first).")
    token: str = Field(description="The signed token inside the links.")


class CaseCreated(CaseStatus):
    link: CaseLinks
    created: bool = Field(description="false when the CRM reference or loan number already had an open case.")


class EmailSent(BaseModel):
    ok: bool
    urid: str


class ApiError(BaseModel):
    detail: str


def _errors(*codes: int) -> dict:
    words = {401: "Missing or wrong X-Api-Key.", 404: "No case with this URID.",
             409: "Not possible in the case's current state (see detail).", 422: "The request is not valid.",
             502: "The email provider refused the message (see detail).", 503: "Not configured on this server."}
    return {c: {"model": ApiError, "description": words[c]} for c in codes}


def case_status(engine: Engine, case: Case, delivery=None) -> dict:
    product = engine.product(case)
    docs = engine.store.documents(case.customer_id)
    applicable = product.documents_for(case.profile) if product else []
    pending = {r.id for r in engine._pending(case.customer_id, product)} if product else set()
    latest = {d.requirement_id: d for d in docs if d.requirement_id}
    return {
        "urid": case.urid, "crm_ref": case.crm_id, "application_no": case.application_no,
        "status": case.stage, "step": case.state,
        "bound": case.bound, "channel": case.channel if case.bound else None, "has_phone": bool(engine.phone_of(case)),
        "has_email": bool(case.email),
        "product": {"id": case.product_id, "name": product.name} if product else None,
        "config_version": case.config_version, "applicant": case.profile,
        "consent_given_at": case.consent_at.isoformat() if case.consent_at else None,
        "opted_out": bool(case.opted_out_at),
        "requirements": [{"id": r.id, "name": r.name,
                          "status": "pending" if r.id in pending else latest[r.id].status if r.id in latest else "met"}
                         for r in applicable],
        "outstanding": [r.name for r in applicable if r.id in pending]
                       + (["Application form"] if engine._form_needed(case) else []),
        "validation_summary": {"flags": case.rm_reasons,
                               "rejected_attempts": sum(1 for d in docs if d.status == "rejected")},
        "delivery": delivery.status(case) if delivery else None,
        "delivered_at": case.delivered_at.isoformat() if case.delivered_at else None,
    }


def make_router(engine: Engine, api_key: str, *, linker, delivery=None, on_created=None, mailer=None) -> APIRouter:
    """linker(case) -> {"telegram": url | None, "web": url | None, "token": signed token}."""
    def auth(x_api_key: str | None = Security(API_KEY_HEADER)) -> None:
        if not hmac.compare_digest(x_api_key or "", api_key):
            raise HTTPException(401, "invalid API key")

    r = APIRouter(prefix="/cases", dependencies=[Depends(auth)], tags=["Cases"], responses=_errors(401))

    def link_for(case: Case) -> dict:
        return linker(case)

    def get(urid: str) -> Case:
        case = engine.store.get_case_by_urid(urid)
        if not case:
            raise HTTPException(404, "no such case")
        return case

    @r.post("", status_code=201, response_model=CaseCreated, summary="Create a case (or get the open one)",
            responses={200: {"model": CaseCreated, "description": "This loan already has an open case: it is "
                             "returned unchanged, with the same link."}, **_errors(422)})
    async def create(body: CaseIn, response: Response) -> dict:
        """Opens a case for one loan application and returns its URID and the customer's chat link.

        Safe to retry: the same `crm_ref` or `application_no` returns the same open case (200) and the same link,
        never a second case. On a new case (201) the customer is welcomed on the configured channels (Telegram,
        WhatsApp or SMS through Karix, and email), and the link is written back to the CRM record."""
        if body.product_id not in engine.cfg.products:
            raise HTTPException(422, f"unknown product_id; configured: {', '.join(engine.cfg.products)}")
        loan = (body.application_no or "").strip() or None
        existing = engine.store.open_case_for_crm(body.crm_ref) or (engine.store.open_case_for_loan(loan) if loan else None)
        if existing:
            response.status_code = 200
            return case_status(engine, existing, delivery) | {"link": link_for(existing), "created": False}
        from vrm.integrations.crm import normalize_phone
        phone = normalize_phone(body.customer.phone, engine.cfg.crm.default_country_code)
        case = engine.create_linked_case(body.crm_ref, body.product_id, body.customer.name, body.profile, phone,
                                         loan, links.normalize_email(body.customer.email))
        out = case_status(engine, case, delivery) | {"link": link_for(case), "created": True}
        if on_created:
            await on_created(case, out["link"])
        return out

    @r.get("/{urid}", response_model=CaseStatus, summary="Get a case's status", responses=_errors(404))
    def status(urid: str) -> dict:
        """Progress of one case: what is outstanding, each document's status, RM flags and delivery state.
        Poll this, or receive the delivery package when the case is complete."""
        return case_status(engine, get(urid), delivery)

    @r.post("/{urid}/email-link", response_model=EmailSent, summary="Email the chat link again",
            responses=_errors(404, 409, 502, 503))
    async def email_link(urid: str) -> dict:
        """Sends the welcome and the case's chat link (the same link as before) to the customer's email."""
        case = get(urid)
        if mailer is None:
            raise HTTPException(503, "email is not configured")
        if not case.email or case.opted_out_at:
            raise HTTPException(409, "the case has no email address, or the customer opted out")
        if not await mailer.invite(case):
            last = [r["text"] for r in engine.store.timeline(case.customer_id) if r["kind"] == "email"][-1:]
            raise HTTPException(502, last[0] if last else "the email could not be sent")
        return {"ok": True, "urid": case.urid}

    @r.post("/{urid}/deliver", response_model=CaseStatus, summary="Deliver the package now",
            responses=_errors(404, 409, 503))
    async def deliver(urid: str) -> dict:
        """Sends the case's package to the receiving system now, instead of waiting for automatic delivery.
        Only for a case that is ready (409 otherwise); a delivered case is returned as it is."""
        case = get(urid)
        if delivery is None:
            raise HTTPException(503, "no destination is configured")
        if case.stage == "delivered":
            return case_status(engine, case, delivery)
        if case.stage not in ("ready", "delivering"):
            raise HTTPException(409, f"case is not ready for delivery (status: {case.stage})")
        await delivery.deliver(case, by="API")
        return case_status(engine, engine.store.get_case_by_urid(urid), delivery)

    return r
