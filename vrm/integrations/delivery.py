"""Delivering a validated case package to the configured receiving system.

Delivered means acknowledged. A case becomes "delivered" only when the destination answers with an ack id;
a request that was merely sent proves nothing.
  - Every package carries an Idempotency-Key (URID + config version + content hash), so a resend can never
    create a second record at the destination.
  - Server errors (5xx, 408, 429) and connection failures are retried with backoff.
  - After a timeout the outcome is unknown: the service first asks the destination (GET <url>/<key>) whether
    it already has the package, and only resends if it does not.
  - Any other 4xx means the destination refused the package: no retry; the case goes to the RM with the reason.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
from datetime import timedelta
from typing import Awaitable, Callable

import httpx

from vrm.channels.dispatch import Dispatcher
from vrm.core.config import DestinationConfig
from vrm.core.engine import Engine, Outbound
from vrm.core.store import Case

log = logging.getLogger(__name__)
RETRYABLE = {408, 425, 429}


def build_package(engine: Engine, case: Case) -> dict:
    """The output package: authorised structured data and validated documents, without internal logs."""
    product = engine.product(case)
    cfg = engine.config_for(case)
    docs = [d for d in engine.store.documents(case.customer_id) if d.status in ("accepted", "flagged")]
    names = {r.id: r.name for r in product.documents}
    consent = next((e["text"] for e in reversed(engine.store.timeline(case.customer_id)) if e["kind"] == "consent"
                    and e["text"].startswith("Consent given")), None)
    return {
        "urid": case.urid,
        "crm_reference": case.crm_id,
        "product": {"id": case.product_id, "name": product.name},
        "config_version": case.config_version or cfg.version,
        "applicant": {"name": case.full_name or case.display_name, **case.profile},
        "application_form": case.form_data or {},
        "documents": [{"requirement_id": d.requirement_id, "requirement": names.get(d.requirement_id),
                       "status": d.status, "document_type": d.doc_type,
                       "fields": {k: v for k, v in d.data.items()
                                  if v not in (None, "", []) and k not in ("readable", "quality_issues")},
                       "notes": d.reasons} for d in docs],
        "validation_summary": {
            "requirements": [r.name for r in product.documents_for(case.profile)],
            "all_requirements_met": not engine._pending(case.customer_id, product),
            "flags_reviewed_by_rm": case.rm_reasons,
        },
        "consent": {"given_at": case.consent_at.isoformat() if case.consent_at else None, "record": consent},
    }


def idempotency_key(package: dict) -> str:
    digest = hashlib.sha256(json.dumps(package, sort_keys=True, default=str).encode()).hexdigest()[:12]
    return f"{package['urid']}:{package['config_version']}:{digest}"


class DeliveryService:
    def __init__(self, engine: Engine, dispatcher: Dispatcher, dest: DestinationConfig, *,
                 http: httpx.AsyncClient | None = None,
                 on_change: Callable[[Case, str, str | None], Awaitable[None]] | None = None):
        self.engine, self.dispatcher, self.dest = engine, dispatcher, dest
        self.store = engine.store
        self.http = http or httpx.AsyncClient()
        self.on_change = on_change  # e.g. update the CRM record: (case, status, ack_id)
        self.api_key = os.environ.get(dest.api_key_env, "") if dest.api_key_env else ""
        self.url = os.environ.get("DESTINATION_URL") or dest.url
        engine.delivery_enabled = True

    def _headers(self, **extra) -> dict:
        return ({self.dest.auth_header: self.api_key} if self.api_key else {}) | extra

    # ------------------------------------------------------------------ public
    async def deliver(self, case: Case, *, by: str = "auto") -> dict:
        """Start (or continue) delivery of the case's current package. Returns the delivery status."""
        now = self.engine.clock()
        package = build_package(self.engine, case)
        key = idempotency_key(package)
        existing = self.store.delivery(key)
        if existing and existing["status"] == "acknowledged":
            return self.status(case)
        self.store.create_delivery(case.urid, case.customer_id, key, package, now)
        if existing and existing["status"] == "failed":  # an RM retry of a refused package
            self.store.update_delivery(key, now, status="pending", attempts=0, next_attempt_at=now)
        self.store.update_case(case.customer_id, stage="delivering")
        self.store.log(case.customer_id, "system", "delivery", f"Delivery to {self.dest.name} started ({by})", now)
        await self.attempt(key)
        return self.status(self.store.get_case(case.customer_id))

    async def run_due(self) -> None:
        """Deliver newly ready cases (auto trigger) and retry or reconcile deliveries that are due."""
        if self.dest.trigger == "auto":
            for case in self.store.all_cases():
                if case.stage == "ready":
                    await self.deliver(case)
        for row in self.store.due_deliveries(self.engine.clock()):
            await self.attempt(row["idempotency_key"])

    def status(self, case: Case) -> dict:
        row = self.store.latest_delivery(case.urid) if case.urid else None
        if not row:
            return {"status": "not_started"}
        return {"status": row["status"], "attempts": row["attempts"], "ack_id": row["ack_id"],
                "last_error": row["last_error"], "idempotency_key": row["idempotency_key"],
                "updated_at": row["updated_at"], "destination": self.dest.name}

    # ------------------------------------------------------------------ one attempt
    async def attempt(self, key: str) -> str:
        row = self.store.delivery(key)
        if not row or row["status"] in ("acknowledged", "failed"):
            return row["status"] if row else "missing"
        now = self.engine.clock()
        if row["status"] == "unknown":  # a previous send timed out: did it arrive?
            try:
                r = await self.http.get(f"{self.url.rstrip('/')}/{key}", headers=self._headers(),
                                        timeout=self.dest.timeout_seconds)
                if r.status_code == 200 and r.json().get("ack_id"):
                    return await self._acknowledged(row, r.json()["ack_id"], note="confirmed after a timeout")
                if r.status_code != 404:
                    return await self._retry(row, f"status check returned {r.status_code}", status="unknown")
            except (httpx.HTTPError, ValueError) as e:
                return await self._retry(row, f"status check failed: {type(e).__name__}", status="unknown")
        attempts = row["attempts"] + 1
        self.store.update_delivery(key, now, attempts=attempts)
        row = self.store.delivery(key)
        try:
            r = await self.http.post(self.url, json=json.loads(row["payload"]), timeout=self.dest.timeout_seconds,
                                     headers=self._headers(**{"Idempotency-Key": key}))
        except (httpx.ConnectError, httpx.ConnectTimeout) as e:  # nothing reached the destination
            return await self._retry(row, f"could not connect: {type(e).__name__}", status="pending")
        except httpx.TimeoutException:
            return await self._retry(row, "timed out waiting for an acknowledgement", status="unknown")
        except httpx.HTTPError as e:
            return await self._retry(row, f"{type(e).__name__}", status="unknown")
        if 200 <= r.status_code < 300:
            ack = _json(r).get("ack_id")
            if ack:
                return await self._acknowledged(row, ack)
            return await self._retry(row, f"{r.status_code} without an acknowledgement id", status="unknown")
        if r.status_code in RETRYABLE or r.status_code >= 500:
            return await self._retry(row, f"{r.status_code} {_detail(r)}", status="pending")
        return await self._failed(row, f"{self.dest.name} refused the package: {r.status_code} {_detail(r)}")

    # ------------------------------------------------------------------ outcomes
    async def _acknowledged(self, row, ack_id: str, note: str = "") -> str:
        now = self.engine.clock()
        cid = row["customer_id"]
        self.store.update_delivery(row["idempotency_key"], now, status="acknowledged", ack_id=ack_id, last_error=None)
        self.store.update_case(cid, stage="delivered", delivered_at=now)
        self.store.log(cid, "system", "delivery",
                       f"Delivered to {self.dest.name}: acknowledgement {ack_id}" + (f" ({note})" if note else ""), now)
        case = self.store.get_case(cid)
        msg = self.engine._say(cid, f"Your application (ref {case.urid}) has been submitted. "
                                    f"{self.engine.config_for(case).client.rm_name_cap} will keep you updated.", now)
        await self.dispatcher.deliver(msg + [Outbound("rm", f"Delivered: {self.engine._who(case)} "
                                                            f"({case.urid}), ack {ack_id}", cid, kind="alert")])
        await self._notify(case, "delivered", ack_id)
        return "acknowledged"

    async def _retry(self, row, error: str, *, status: str) -> str:
        now = self.engine.clock()
        if row["attempts"] >= self.dest.max_attempts:
            return await self._failed(row, f"Delivery to {self.dest.name} failed after {row['attempts']} attempts: {error}")
        delay = self.dest.retry_seconds * 2 ** max(row["attempts"] - 1, 0)
        self.store.update_delivery(row["idempotency_key"], now, status=status, last_error=error,
                                   next_attempt_at=now + timedelta(seconds=delay))
        self.store.log(row["customer_id"], "system", "delivery",
                       f"Not delivered yet ({error}); {'checking' if status == 'unknown' else 'retrying'} "
                       f"in {delay}s", now)
        return status

    async def _failed(self, row, reason: str) -> str:
        now = self.engine.clock()
        cid = row["customer_id"]
        self.store.update_delivery(row["idempotency_key"], now, status="failed", last_error=reason)
        await self.dispatcher.deliver(self.engine._escalate(cid, reason, now))
        await self._notify(self.store.get_case(cid), "delivery_failed", None)
        return "failed"

    async def _notify(self, case: Case, status: str, ack_id: str | None) -> None:
        if self.on_change:
            try:
                await self.on_change(case, status, ack_id)
            except Exception:
                log.exception("delivery status callback failed for %s", case.urid)


def _json(r: httpx.Response) -> dict:
    try:
        body = r.json()
        return body if isinstance(body, dict) else {}
    except ValueError:
        return {}


def _detail(r: httpx.Response) -> str:
    body = _json(r)
    return str(body.get("detail") or body.get("error") or r.text[:200])
