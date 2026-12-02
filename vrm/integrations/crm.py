"""CRM integration: a customer added in the CRM starts an outreach conversation.

EspoCRM (scripts/espocrm_setup.py sets this up):
  - a webhook on event `Lead.create` posting to <VRM>/crm/espocrm/webhook
  - ESPOCRM_WEBHOOK_ID and ESPOCRM_WEBHOOK_SECRET from that webhook record

EspoCRM sends a JSON array of records (every attribute on `create`) from its "Process Webhook Queue"
scheduled job, signed with  Signature: base64("<webhook id>:" + hex(HMAC-SHA256(body, secret))).
It retries on 4xx (except 410, which deletes the webhook) and on timeouts.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import os
import re
from dataclasses import dataclass
from datetime import datetime, timedelta

import httpx
from fastapi import APIRouter, HTTPException, Request

from vrm.channels.dispatch import Dispatcher
from vrm.core import links
from vrm.core.config import ClientConfig
from vrm.core.engine import Engine

log = logging.getLogger(__name__)

WEBHOOK_PATH = "/crm/espocrm/webhook"


@dataclass
class Lead:
    crm_id: str | None
    customer_id: str          # namespaced, e.g. "wa:919800000000" or "em:ravi@example.com"
    name: str | None
    product_id: str | None
    phone: str | None = None  # digits with country code, for a voice call


def espocrm_signature(webhook_id: str, secret: str, body: bytes) -> str:
    digest = hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
    return base64.b64encode(f"{webhook_id}:{digest}".encode()).decode()


def verify_espocrm(header: str | None, webhook_id: str, secret: str, body: bytes) -> bool:
    return bool(header) and hmac.compare_digest(header, espocrm_signature(webhook_id, secret, body))


def normalize_phone(raw: str | None, default_country_code: str) -> str | None:
    """To WhatsApp's wa_id form: country code + number, digits only."""
    digits = re.sub(r"\D", "", raw or "")
    if digits.startswith("00"):
        digits = digits[2:]
    elif len(digits) == 11 and digits.startswith("0"):
        digits = default_country_code + digits[1:]
    elif len(digits) == 10:
        digits = default_country_code + digits
    return digits if 11 <= len(digits) <= 15 else None


def match_product(record: dict, cfg: ClientConfig) -> str | None:
    field = cfg.crm.product_field
    raw = str(record.get(field) or "").strip().lower() if field else ""
    if not raw:
        return None
    return next((pid for pid, p in cfg.products.items() if raw in (pid.lower(), p.name.lower())), None)


def lead_from_record(record: dict, cfg: ClientConfig, available: set[str]) -> Lead | None:
    """Pick the customer's channel: the first preferred one with both a contact and a running adapter.

    If no preferred channel is running, the first one with a contact is used, so the case still opens
    and shows in the console (delivery logs a warning). None when the record has no phone or email.
    """
    contacts = {
        "wa": normalize_phone(record.get("phoneNumber"), cfg.crm.default_country_code),
        "em": (record.get("emailAddress") or "").strip().lower() or None,
    }
    usable = [p for p in cfg.crm.channel_preference if contacts.get(p)]
    if not usable:
        return None
    prefix = next((p for p in usable if p in available), usable[0])
    return Lead(record.get("id"), f"{prefix}:{contacts[prefix]}", lead_name(record), match_product(record, cfg),
                phone=contacts["wa"])


def lead_name(record: dict) -> str | None:
    name = " ".join(filter(None, [record.get("firstName"), record.get("lastName")])).strip() or record.get("name")
    if name and not any(ch.isalpha() for ch in name):
        return None  # EspoCRM names a nameless lead after its phone number; don't greet the customer with it
    return name or None


class EspoCRMClient:
    """Writes case progress back to the CRM record (custom Lead fields created by scripts/espocrm_setup.py)."""
    FIELDS = {"urid": "cVrmUrid", "link": "cVrmLink", "status": "cVrmStatus", "ack": "cVrmAck"}
    STATUS = {"created": "Waiting for customer", "delivered": "Delivered", "delivery_failed": "Delivery failed"}

    def __init__(self, base_url: str, headers: dict, http: httpx.AsyncClient | None = None):
        self.base = base_url.rstrip("/") + "/api/v1"
        self.headers = headers
        self.http = http or httpx.AsyncClient(timeout=15)
        self.missing: set[str] = set()  # leads the CRM says it does not have (404): not written to again

    @classmethod
    def from_env(cls) -> "EspoCRMClient | None":
        url = os.environ.get("ESPOCRM_URL")
        if not url:
            return None
        if os.environ.get("ESPOCRM_API_KEY"):  # an API user: the safer choice outside a PoC
            return cls(url, {"X-Api-Key": os.environ["ESPOCRM_API_KEY"]})
        user, password = os.environ.get("ESPOCRM_ADMIN_USER"), os.environ.get("ESPOCRM_ADMIN_PASSWORD")
        if not (user and password):
            return None
        return cls(url, {"Espo-Authorization": base64.b64encode(f"{user}:{password}".encode()).decode()})

    async def update_lead(self, lead_id: str, **values) -> bool:
        if lead_id in self.missing:
            return False
        body = {self.FIELDS[k]: v for k, v in values.items() if k in self.FIELDS}
        if "status" in values:
            body[self.FIELDS["status"]] = self.STATUS.get(values["status"], values["status"])
        try:
            r = await self.http.put(f"{self.base}/Lead/{lead_id}", json=body, headers=self.headers)
        except httpx.HTTPError as e:
            log.warning("CRM write-back to Lead %s failed: %s", lead_id, e)
            return False
        if r.status_code == 404:  # e.g. a case API reference that is not an EspoCRM lead, or a deleted lead
            self.missing.add(lead_id)
            log.warning("CRM has no Lead %s; not writing to it again", lead_id)
            return False
        if r.status_code >= 400:
            log.warning("CRM write-back to Lead %s refused (%s): %s", lead_id, r.status_code,
                        r.headers.get("X-Status-Reason") or r.text[:200])
            return False
        return True


FINAL_STATUSES = ("Delivered", "Closed", "Opted out")  # nothing changes after these, so they are not checked again


def crm_status_of(engine: Engine, case) -> str:
    """The Virtual RM status the case's CRM record should show, in the RM's words (the field holds 255 characters)."""
    if case.opted_out_at:
        return "Opted out"
    if case.stage == "needs_rm":
        last = engine.store.latest_delivery(case.urid) if case.urid else None
        if last and last["status"] == "failed":
            return EspoCRMClient.STATUS["delivery_failed"]
        return (f"Needs RM review: {case.rm_reasons[0]}" if case.rm_reasons else "Needs RM review")[:255]
    fixed = {"ready": "Documents complete", "delivering": "Delivering", "delivered": EspoCRMClient.STATUS["delivered"],
             "complete": "Moved to credit", "closed": "Closed"}
    if case.stage in fixed:
        return fixed[case.stage]
    if not case.bound:
        return EspoCRMClient.STATUS["created"]
    documents = engine.progress(case)["documents"]
    if not documents:
        return "In progress"
    received = sum(d["status"] in ("received", "checking") for d in documents)
    return f"In progress: {received} of {len(documents)} documents"


class CrmStatusSync:
    """Keeps each CRM record's Virtual RM status in step with its case, so the CRM shows what the console shows.

    Each run works out the status every CRM case should show (crm_status_of) and writes only those that differ from
    the one last written (cases.crm_status). A write the CRM does not take (EspoCRM asleep or down, a deleted lead)
    is tried again after RETRY_SECONDS, so the CRM catches up on its own; a lead the CRM does not have is skipped.
    """
    RETRY_SECONDS = 300

    def __init__(self, engine: Engine, client: EspoCRMClient):
        self.engine, self.client = engine, client
        self._retry_at: dict[str, datetime] = {}  # case -> when to try again, after a failed write

    async def run(self) -> int:
        """One pass over the open CRM cases. Returns how many records were updated."""
        now, store, updated = self.engine.clock(), self.engine.store, 0
        for case in store.cases_for_crm(skip_statuses=FINAL_STATUSES):
            if case.crm_id in self.client.missing or self._retry_at.get(case.customer_id, now) > now:
                continue
            status = crm_status_of(self.engine, case)
            if status == case.crm_status:
                continue
            extra = {}
            if case.stage == "delivered":  # in case the write at delivery time did not reach the CRM
                last = store.latest_delivery(case.urid)
                extra["ack"] = (last["ack_id"] if last else None) or ""
            updated += await self.write(case, status, **extra)
        return updated

    async def write(self, case, status: str, **fields) -> bool:
        """Write a status (a STATUS key or the words themselves) and any other fields; remember it once accepted."""
        words = EspoCRMClient.STATUS.get(status, status)
        if await self.client.update_lead(case.crm_id, status=words, **fields):
            self.engine.store.update_case(case.customer_id, crm_status=words)
            self._retry_at.pop(case.customer_id, None)
            return True
        self._retry_at[case.customer_id] = self.engine.clock() + timedelta(seconds=self.RETRY_SECONDS)
        return False


async def reach_out(engine: Engine, dispatcher: Dispatcher, lead: Lead, voice=None) -> bool:
    """Call the customer when voice is on and it is calling hours; otherwise (or if the call fails) write.

    After a call, the written follow-up waits for the call result (vrm/channels/voice.py). False if the case was
    already open.
    """
    if voice and lead.phone and voice.can_call_now():
        if not engine.open_crm_case(lead.customer_id, lead.name, lead.product_id, crm_id=lead.crm_id):
            return False
        if await voice.call(lead.customer_id, lead.phone):
            return True
        await dispatcher.deliver(engine.outreach(lead.customer_id))
        return True
    out = await engine.start_outreach(lead.customer_id, lead.name, lead.product_id, crm_id=lead.crm_id)
    if out and voice and lead.phone:
        engine.store.log(lead.customer_id, "system", "call", "Outside calling hours: wrote instead of calling",
                         engine.clock())
    await dispatcher.deliver(out)
    return bool(out)


async def open_linked_case(engine: Engine, record: dict, linker, crm_client, voice=None, mailer=None,
                           announce=None) -> bool:
    """Telegram- or web-chat-first: create a URID case that waits for the customer, put its link on the CRM
    record, and (crm.email_link) email the welcome and the link to the customer."""
    cfg = engine.cfg
    app_field = cfg.crm.application_no_field
    app_no = (str(record.get(app_field) or "").strip() or None) if app_field else None
    existing = engine.store.open_case_for_crm(record["id"]) or (engine.store.open_case_for_loan(app_no) if app_no else None)
    if existing:  # CRM retries, repeat leads and a second lead for the same loan never open a second case
        if crm_client and existing.crm_id != record["id"]:
            await crm_client.update_lead(record["id"], urid=existing.urid, link=links.primary(linker(existing)))
        return False
    profile = {field_id: record.get(attr) for field_id, attr in cfg.crm.profile_fields.items() if record.get(attr)}
    phone = normalize_phone(record.get("phoneNumber"), cfg.crm.default_country_code)
    email = links.normalize_email(record.get("emailAddress"))
    case = engine.create_linked_case(record["id"], match_product(record, cfg), lead_name(record), profile, phone,
                                     app_no, email)
    link = linker(case)
    if crm_client and await crm_client.update_lead(record["id"], urid=case.urid, link=links.primary(link),
                                                   status="created"):
        engine.store.update_case(case.customer_id, crm_status=EspoCRMClient.STATUS["created"])
    if announce:  # Telegram (if the customer shared this number with the bot) and email
        await announce(case, link)
    elif mailer and cfg.crm.email_link:
        await mailer.invite(case)
    if voice and phone and cfg.voice.call_new_leads and voice.can_call_now():
        await voice.call(case.customer_id, phone)
    return True


def make_espocrm_router(engine: Engine, dispatcher: Dispatcher, webhook_id: str, secret: str,
                        voice=None, linker=None, crm_client=None, mailer=None, announce=None) -> APIRouter:
    """linker(case) -> {"telegram": url, "web": url, ...}: when given and the CRM prefers "tg" or "wc", leads become
    linked cases (and mailer, a LinkMailer, emails the link)."""
    router = APIRouter()
    linked_first = bool(linker) and engine.cfg.crm.channel_preference[:1] in (["tg"], ["wc"])

    @router.post(WEBHOOK_PATH, summary="EspoCRM lead events (new lead: case, welcome, call)")
    async def espocrm_webhook(request: Request) -> dict:
        body = await request.body()
        if not verify_espocrm(request.headers.get("signature"), webhook_id, secret, body):
            raise HTTPException(401, "invalid signature")
        try:
            records = json.loads(body)
        except ValueError:
            raise HTTPException(400, "invalid JSON")
        if not isinstance(records, list):
            raise HTTPException(400, "expected a JSON array of records")

        started = skipped = 0
        for record in records:
            if linked_first and isinstance(record, dict) and record.get("id"):
                if await open_linked_case(engine, record, linker, crm_client, voice, mailer, announce):
                    started += 1
                else:
                    skipped += 1
                continue
            lead = lead_from_record(record, engine.cfg, set(dispatcher.channels)) if isinstance(record, dict) else None
            if lead is None:
                log.warning("CRM record %s has no usable phone or email; not contacted",
                            record.get("id") if isinstance(record, dict) else "?")
                skipped += 1
                continue
            if await reach_out(engine, dispatcher, lead, voice):
                started += 1
            else:
                skipped += 1
        log.info("EspoCRM webhook: %d outreach started, %d skipped", started, skipped)
        return {"started": started, "skipped": skipped}

    return router


def espocrm_from_env(engine: Engine, dispatcher: Dispatcher, voice=None, linker=None,
                     crm_client=None, mailer=None, announce=None) -> APIRouter | None:
    webhook_id, secret = os.environ.get("ESPOCRM_WEBHOOK_ID"), os.environ.get("ESPOCRM_WEBHOOK_SECRET")
    if not (webhook_id and secret):
        return None
    return make_espocrm_router(engine, dispatcher, webhook_id, secret, voice, linker, crm_client, mailer, announce)
