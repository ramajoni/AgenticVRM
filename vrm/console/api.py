"""JSON API for the Virtual RM console (the "agent OS" UI used by RMs and ops teams).

All routes require the console key (CONSOLE_KEY) in the X-Console-Key header. Without a
configured key the console is disabled - it exposes customer data.
"""
from __future__ import annotations

import hmac
import statistics
from collections import Counter
from datetime import timedelta

from fastapi import APIRouter, Depends, Header, HTTPException, Response
from pydantic import BaseModel, Field

from vrm.builder import construction
from vrm.console.accounts import User
from vrm.core import forms, links
from vrm.core.engine import Engine, Outbound
from vrm.core.store import Case

STAGES = ["new", "collecting", "needs_rm", "ready", "delivering", "delivered", "complete", "closed"]


class NewCaseIn(BaseModel):
    name: str = Field(min_length=1, max_length=120)
    phone: str | None = Field(default=None, max_length=20)
    email: str | None = Field(default=None, max_length=120)
    application_no: str | None = Field(default=None, max_length=60)
    product_id: str
    profile: dict[str, str] = Field(default_factory=dict)  # applicant facts already known, e.g. employment type


class MessageIn(BaseModel):
    text: str


class ResolveIn(BaseModel):
    action: str  # move_to_credit | return_to_collecting | close
    note: str = ""


def make_router(engine: Engine, dispatcher, knowledge, console_key: str, voice=None, delivery=None,
                linker=None, mailer=None, accounts=None, announce=None, services=None, follow_up=None) -> APIRouter:
    """accounts (vrm/console/accounts.py): sign-in with username and password; without it, the console key only."""
    store = engine.store

    class _LiveConfig:  # always the engine's current configuration (it changes when a policy is published)
        def __getattr__(self, name):
            return getattr(engine.cfg, name)

    cfg = _LiveConfig()

    if accounts:
        auth = accounts.require
    else:
        def auth(x_console_key: str = Header(default="")) -> User | None:
            if not console_key or not hmac.compare_digest(x_console_key, console_key):
                raise HTTPException(401, "console key required")
            return None

    def actor(user) -> str:
        """Who did it, for the case timeline: the signed-in person, else the RM named in the configuration."""
        return user.name if user and user.is_person else cfg.client.rm_name

    r = APIRouter(prefix="/api", dependencies=[Depends(auth)])

    # ------------------------------------------------------------ helpers
    def pending_docs(case: Case) -> list[str]:
        if not case.product_id:
            return []
        return [d.name for d in engine._pending(case.customer_id, engine._product(case))]

    def form_status(case: Case) -> str:
        if case.form_submitted_at:
            return "submitted"
        return "pending" if engine._form_needed(case) else "not_required"

    def last_text(cid: str) -> dict | None:
        row = store.db.execute(
            "SELECT direction, kind, text, created_at FROM events WHERE customer_id=? AND direction IN ('in','out')"
            " ORDER BY id DESC LIMIT 1", (cid,)).fetchone()
        return dict(row) if row else None

    def summary(case: Case) -> dict:
        product = engine.product(case)
        docs = store.documents(case.customer_id)
        total = len(product.documents_for(case.profile)) if product else 0
        return {
            "id": case.customer_id, "channel": case.channel, "urid": case.urid, "bound": case.bound,
            "name": case.full_name or case.display_name or case.urid or case.customer_id,
            "applicant": case.profile, "opted_out": bool(case.opted_out_at),
            "consent_at": case.consent_at.isoformat() if case.consent_at else None,
            "config_version": case.config_version, "application_no": case.application_no, "email": case.email,
            "channels": engine.channels_of(case),
            "delivery_status": delivery.status(case)["status"] if delivery else None,
            "product": product.name if product else None, "product_id": case.product_id,
            "stage": case.stage, "state": case.state,
            "pending_documents": pending_docs(case),
            "documents_done": total - len(pending_docs(case)), "documents_total": total,
            "documents_rejected": sum(1 for d in docs if d.status == "rejected"),
            "form": form_status(case), "nudges": case.nudge_count, "rm_reasons": case.rm_reasons,
            "created_at": case.created_at.isoformat(), "last_customer_at": case.last_customer_at.isoformat(),
            "completed_at": case.completed_at.isoformat() if case.completed_at else None,
            "last_message": last_text(case.customer_id),
            "live_with": case.rm_handler,  # an RM talking with the customer directly
        }

    def get_case(cid: str) -> Case:
        case = store.get_case(cid)
        if not case:
            raise HTTPException(404, "case not found")
        return case

    # ------------------------------------------------------------ overview
    @r.get("/overview")
    def overview() -> dict:
        now = engine.clock()
        cases = store.all_cases()
        since = (now - timedelta(hours=24)).isoformat()
        ev = Counter(f"{row['direction']}:{row['kind']}" for row in store.db.execute(
            "SELECT direction, kind FROM events WHERE created_at >= ?", (since,)))
        docs = Counter(row["status"] for row in store.db.execute(
            "SELECT status FROM documents WHERE created_at >= ?", (since,)))
        durations = [(c.completed_at - c.created_at).total_seconds() / 3600
                     for c in cases if c.completed_at]
        funnel = [
            ("Started", len(cases)),
            ("Product chosen", sum(1 for c in cases if c.product_id)),
            ("Form submitted", sum(1 for c in cases if c.form_submitted_at)),
            ("Documents complete", sum(1 for c in cases if c.completed_at)),
            ("Delivered" if delivery else "Moved to credit",
             sum(1 for c in cases if c.stage in ("complete", "delivered"))),
        ]
        need = sorted((c for c in cases if c.stage == "needs_rm"), key=lambda c: c.last_customer_at)
        return {
            "client": cfg.client.name, "rm_name": cfg.client.rm_name, "now": now.isoformat(),
            "stages": {s: sum(1 for c in cases if c.stage == s) for s in STAGES},
            "channels": dict(Counter(c.channel for c in cases)),
            "products": dict(Counter(engine._product_name(c) for c in cases if c.product_id)),
            "funnel": [{"label": label, "count": n} for label, n in funnel],
            "last_24h": {
                "messages_in": ev["in:text"] + ev["in:file"] + ev["in:form"],
                "agent_messages": ev["out:text"], "nudges": ev["out:nudge"],
                "escalations": ev["system:escalation"], "handoffs_to_credit": ev["system:handoff"],
                "documents_accepted": docs["accepted"] + docs["flagged"], "documents_rejected": docs["rejected"],
                "documents_partial": docs["partial"],
            },
            "median_hours_to_complete": round(statistics.median(durations), 1) if durations else None,
            "needs_you": [summary(c) for c in need[:5]],
            "active_channels": sorted(dispatcher.channels),
        }

    # ------------------------------------------------------------ cases
    @r.get("/cases")
    def cases(stage: str | None = None, channel: str | None = None, q: str | None = None) -> list[dict]:
        out = []
        for c in sorted(store.all_cases(), key=lambda c: c.last_customer_at, reverse=True):
            if stage and c.stage != stage or channel and c.channel != channel:
                continue
            s = summary(c)
            if q and q.lower() not in f"{s['name']} {s['id']} {s['urid']} {s['product']}".lower():
                continue
            out.append(s)
        return out

    @r.post("/cases", status_code=201)
    async def new_case(body: NewCaseIn, response: Response, user=Depends(auth)) -> dict:
        """The RM adds a customer: one case per loan number, its links, and the welcome by email when there is one."""
        if body.product_id not in engine.cfg.products:
            raise HTTPException(422, "Choose one of the configured products.")
        loan = (body.application_no or "").strip() or None
        email = links.normalize_email(body.email) if (body.email or "").strip() else None
        if (body.email or "").strip() and not email:
            raise HTTPException(422, "That email address does not look right.")
        case = store.open_case_for_loan(loan) if loan else None
        created = case is None
        if created:
            from vrm.integrations.crm import normalize_phone
            phone = normalize_phone(body.phone, engine.cfg.crm.default_country_code)
            case = engine.create_linked_case(None, body.product_id, " ".join(body.name.split()), body.profile, phone,
                                             loan, email)
            store.log(case.customer_id, "system", "rm", f"{actor(user)} added the customer in the console",
                      engine.clock())
        else:
            response.status_code = 200
        link = linker(case) if linker else {}
        outreach = {}
        if created and announce:  # announce(case, link): Telegram (if the number is known there) and email
            outreach = await announce(case, link)
            case = store.get_case_by_urid(case.urid)  # Telegram may have started it: the case now has a chat
        elif created and mailer and case.email and engine.config_for(case).crm.email_link:
            ok = await mailer.invite(case)
            last = [r["text"] for r in store.timeline(case.customer_id) if r["kind"] == "email"][-1:]
            outreach = {"email": {"sent": ok, "detail": last[0] if last else ""}}
        return {"id": case.customer_id, "urid": case.urid, "created": created, "name": case.display_name,
                "application_no": case.application_no, "email": case.email,
                "email_result": outreach.get("email"), "telegram_result": outreach.get("telegram"),
                "outreach": outreach,
                "links": {"web": link.get("web"), "telegram": link.get("telegram")}}

    @r.get("/cases/{cid}")
    def case_detail(cid: str) -> dict:
        case = get_case(cid)
        product = engine.product(case)
        docs = store.documents(cid)
        requirements = []
        if product:
            for req in product.documents_for(case.profile):
                attempts = [d for d in docs if d.requirement_id == req.id]
                latest = attempts[-1] if attempts else None
                requirements.append({
                    "id": req.id, "name": req.name,
                    "status": latest.status if latest else "pending", "attempts": len(attempts),
                    "reasons": latest.reasons if latest else [],
                    "extracted": {k: v for k, v in (latest.data if latest else {}).items()
                                  if v not in (None, "", []) and k not in ("readable", "quality_issues")},
                })
        labels = {f.id: f.label for f in product.form_fields} if product else {}
        return summary(case) | {
            "requirements": requirements,
            "form_data": [{"label": labels.get(k, k), "value": v} for k, v in (case.form_data or {}).items()],
            "timeline": [dict(row) for row in store.timeline(cid)],
            "waiting_for": engine.waiting_for(case),
            "brief": engine.brief(case),
            "form_status": [{"label": f.label, "value": v, "source": src,
                             "from_document": next((r.name for r in (engine._pending(case.customer_id, product) if product else [])
                                                    if f.verify_against and f.verify_against in r.required_fields), None)}
                            for f, v, src in engine.form_status(case)],
            "applicant_view": [[f.id.replace("_", " ").capitalize(), f.options.get(case.profile[f.id], case.profile[f.id])]
                               for f in (product.applicant_fields if product else []) if f.id in case.profile],
            "can_call": voice is not None and bool(engine.phone_of(case)) and not case.opted_out_at,
            "call_hours": list(voice.cfg.allowed_hours) if voice else None,  # shown before the RM tries
            "call_now_ok": bool(voice and voice.can_call_now()),
            "call_pending": bool(case.voice_attempt_id),
            # where an RM message also goes when the chat cannot notify the customer (web chat, link not opened)
            "also_by": follow_up.channels(case) if follow_up and (
                not case.bound or (case.last_address or case.customer_id).startswith("wc:")) else [],
            "can_email": mailer is not None and bool(case.email) and not case.opted_out_at
                         and case.stage not in ("closed", "delivered"),
            "delivery": delivery.status(case) if delivery else None,
            "can_deliver": delivery is not None and case.state == "done"
                           and case.stage in ("ready", "needs_rm", "delivering"),
            "link": (links.primary(linker(case)) or None)
                    if linker and (not case.bound or case.customer_id.startswith("wc:")) else None,
        }

    @r.post("/cases/{cid}/message")
    async def send_message(cid: str, body: MessageIn, user=Depends(auth)) -> dict:
        """The RM writes to the customer, signed with their own name. During a takeover this is the live chat."""
        get_case(cid)
        text = body.text.strip()
        if not text:
            raise HTTPException(400, "empty message")
        now = engine.clock()
        store.log(cid, "out", "rm", f"{actor(user)}: {text}", now)
        await dispatcher.deliver([Outbound("customer", f"{actor(user)}: {text}", cid, kind="rm")])
        return {"ok": True}

    @r.post("/cases/{cid}/takeover")
    async def take_over(cid: str, user=Depends(auth)) -> dict:
        """Human to human: the RM takes the conversation; the Virtual RM pauses until it is handed back."""
        case = get_case(cid)
        if case.opted_out_at or case.stage in ("closed", "delivered"):
            raise HTTPException(409, "This conversation is closed or the customer opted out.")
        await dispatcher.deliver(engine.take_over(cid, actor(user)))
        return summary(store.get_case(cid))

    @r.post("/cases/{cid}/handback")
    async def hand_back(cid: str, user=Depends(auth)) -> dict:
        """The RM hands the conversation back to the Virtual RM, which carries on where it was."""
        get_case(cid)
        await dispatcher.deliver(engine.hand_back(cid, actor(user)))
        return summary(store.get_case(cid))

    @r.post("/cases/{cid}/resolve")
    async def resolve(cid: str, body: ResolveIn, user=Depends(auth)) -> dict:
        case = get_case(cid)
        now = engine.clock()
        note = f" - {body.note}" if body.note else ""
        if body.action == "move_to_credit":
            store.update_case(cid, stage="complete", rm_reasons=[], completed_at=case.completed_at or now)
            store.log(cid, "system", "handoff", f"{actor(user)} moved the case to credit{note}", now)
        elif body.action == "return_to_collecting":
            store.update_case(cid, stage="collecting", rm_reasons=[], nudge_count=0, last_nudge_at=None,
                              state="collecting" if case.product_id and case.full_name else case.state)
            store.log(cid, "system", "rm", f"{actor(user)} handed the case back to the Virtual RM{note}", now)
        elif body.action == "close":
            store.update_case(cid, stage="closed")
            store.log(cid, "system", "rm", f"{actor(user)} closed the case{note}", now)
        else:
            raise HTTPException(400, "unknown action")
        return summary(store.get_case(cid))

    @r.post("/cases/{cid}/deliver")
    async def deliver(cid: str, user=Depends(auth)) -> dict:
        """The RM sends a complete case to the receiving system (for a flagged case: after reviewing it)."""
        case = get_case(cid)
        if delivery is None:
            raise HTTPException(503, "No destination is configured.")
        if case.state != "done":
            raise HTTPException(409, "The case is not complete yet.")
        if case.stage not in ("ready", "needs_rm", "delivering"):
            raise HTTPException(409, f"The case cannot be delivered from status {case.stage}.")
        now = engine.clock()
        if case.stage == "needs_rm":
            store.log(cid, "system", "rm", f"{actor(user)} reviewed and approved delivery: "
                                           + "; ".join(case.rm_reasons), now)
        await delivery.deliver(store.get_case(cid), by=cfg.client.rm_name)
        return summary(store.get_case(cid))

    @r.post("/cases/{cid}/email-link")
    async def email_link(cid: str, user=Depends(auth)) -> dict:
        """The RM (re)sends the customer's welcome and chat link by email."""
        case = get_case(cid)
        if mailer is None:
            raise HTTPException(503, "Email is not configured.")
        if not case.email:
            raise HTTPException(400, "This case has no email address.")
        if case.opted_out_at:
            raise HTTPException(409, "The customer opted out of contact.")
        store.log(cid, "system", "rm", f"{actor(user)} asked the Virtual RM to email the chat link", engine.clock())
        if not await mailer.invite(case):
            last = [r["text"] for r in store.timeline(cid) if r["kind"] == "email"][-1:]
            raise HTTPException(502, last[0] if last else "The email could not be sent.")
        return {"ok": True}

    @r.post("/cases/{cid}/call")
    async def call(cid: str, user=Depends(auth)) -> dict:
        """The RM asks the Virtual RM to phone the customer now (Sarvam voice agent)."""
        case = get_case(cid)
        if voice is None:
            raise HTTPException(503, "Voice calls are not configured.")
        if case.opted_out_at:
            raise HTTPException(409, "The customer opted out of contact.")
        phone = engine.phone_of(case)
        if not phone:
            raise HTTPException(400, "This case has no phone number.")
        if not voice.can_call_now():
            start, end = voice.cfg.allowed_hours
            raise HTTPException(409, f"Calls are allowed between {start}:00 and {end}:00.")
        store.log(cid, "system", "rm", f"{actor(user)} asked the Virtual RM to call", engine.clock())
        attempt = await voice.call(cid, phone)
        if not attempt:
            last = [r["text"] for r in store.timeline(cid) if r["kind"] == "call"][-1:]
            raise HTTPException(502, (last[0] if last else "The call could not be placed.") + " See the case timeline.")
        return {"ok": True, "attempt_id": attempt}

    # ------------------------------------------------------------ agent activity
    @r.get("/activity")
    def activity(limit: int = 60) -> list[dict]:
        rows = store.db.execute(
            "SELECT e.*, c.full_name, c.display_name, c.channel FROM events e LEFT JOIN cases c "
            "ON c.customer_id = e.customer_id ORDER BY e.id DESC LIMIT ?", (min(limit, 200),))
        return [dict(row) | {"name": row["full_name"] or row["display_name"] or row["customer_id"]}
                for row in rows]

    # ------------------------------------------------------------ configuration
    @r.get("/services")
    async def service_status(refresh: bool = False) -> dict:
        """Is each outside service working right now (AI, Sarvam speech and calls, Telegram, email, CRM)?"""
        return await services.results(refresh) if services else {"checked_at": None, "services": []}

    @r.get("/config")
    def config() -> dict:
        return {
            "version": engine.cfg.version, "client": cfg.client.model_dump(), "nudge": cfg.nudge.model_dump(),
            "validation": cfg.validation.model_dump(), "channels_config": cfg.channels.model_dump(),
            "active_channels": sorted(dispatcher.channels), "rm_ids": dispatcher.rm_ids,
            "forms_enabled": bool(engine.form_url),
            "readable_fields": construction.READABLE_FIELDS,
            "products": {pid: p.model_dump() for pid, p in cfg.products.items()},
            "knowledge": {folder: [{"name": n, "chars": len(t)} for n, t in docs]
                          for folder, docs in (knowledge.docs.items() if knowledge else [])},
        }

    @r.get("/forms/{product_id}/preview")
    def form_preview(product_id: str) -> list[dict]:
        if product_id not in cfg.products:
            raise HTTPException(404)
        return forms.form_messages(cfg.products[product_id], cfg.client.name, {})

    return r
