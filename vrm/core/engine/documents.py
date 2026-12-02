"""Documents: each file is read and checked against what the applicant still owes; progress is shown
to the customer and the RM; when everything is in, the case is cross-checked and handed on.
"""
from __future__ import annotations

import logging
import re
from datetime import datetime

from vrm.core.engine.base import Outbound
from vrm.core.store import Case
from vrm.core.validation import check_eligibility, match_requirement, name_similarity, validate

log = logging.getLogger(__name__)


class DocumentsMixin:
    """Checking documents, showing progress, and finishing the documents."""

    async def _on_file(self, customer_id: str, data: bytes, media_type: str, filename: str = "") -> list[Outbound]:
        case = self.store.get_case(customer_id)
        now = self.clock()
        if case and case.state in ("consent", "ask_profile", "ask_name", "choose_product", "form"):
            self.store.log(customer_id, "in", "file", f"{filename or media_type} ({len(data)} bytes)", now)
            return self._say(customer_id, "Thanks! One thing before the documents:", now) + self._resume(case, now, log=False)
        if not case or case.state not in ("collecting", "done"):
            return self._say(customer_id, "Thanks! Before the document, please tell me which product "
                                          "you applied for. Send /start to begin.", now)
        self.store.log(customer_id, "in", "file", f"{filename or media_type} ({len(data)} bytes)", now)
        self._touch(case, now)

        product = self._product(case)
        pending = self._pending(customer_id, product)
        try:
            doc = await self.llm.extract_document(data, media_type, [r.name for r in pending])
        except Exception:
            log.exception("extraction failed for %s", customer_id)
            return self._say(customer_id, "Sorry, I couldn't process that file just now. "
                                          "Could you send it again in a minute?", now)

        req = match_requirement(doc.document_type, pending)
        if req is None:
            already = match_requirement(doc.document_type, product.documents)
            if already:
                msg = f"I already have your {already.name}, thank you. " + self._checklist_text(customer_id)
            else:
                label = doc.document_type.replace("_", " ")
                msg = (f"This looks like a {label}, which isn't on the list for your "
                       f"{product.name}. " + self._checklist_text(customer_id))
            self.store.add_document(customer_id, None, "rejected", doc.document_type,
                                    doc.model_dump(), ["not required"], now)
            return self._say(customer_id, msg, now)

        docs = self.store.documents(customer_id)
        prior = [d for d in docs if d.requirement_id == req.id]
        retries = sum(1 for d in prior if d.status == "rejected")
        months_so_far = sorted({m for d in prior if d.status in ("partial", "accepted", "flagged")
                                for m in d.data.get("statement_months", [])})
        other_names = [n for d in docs if d.status in ("accepted", "flagged")
                       for n in (d.data.get("business_name"),) if n]

        result = validate(doc, req, declared_name=case.full_name, other_names=other_names,
                          months_so_far=months_so_far,
                          name_threshold=self.cfg.validation.name_match_threshold, today=now.date())
        data_json = doc.model_dump()
        if result.months_collected:
            data_json["statement_months"] = result.months_collected
        self.store.add_document(customer_id, req.id, result.status, doc.document_type, data_json,
                                result.customer_reasons + result.rm_reasons, now)
        reasons = "; ".join(result.customer_reasons + result.rm_reasons)
        self.store.log(customer_id, "system", "validation",
                       f"{req.name}: {result.status}" + (f" - {reasons}" if reasons else ""), now)

        out: list[Outbound] = []
        if result.status == "rejected":
            if retries + 1 >= self.cfg.validation.max_retries_per_document:
                out += self._say(customer_id, result.customer_reasons[0] + " " + self.cfg.client.rm_name_cap +
                                 " will also reach out to help with this one.", now)
                out += self._escalate(customer_id, f"{req.name}: {retries + 1} failed attempts. "
                                                   f"Last issue: {result.customer_reasons[0]}", now)
            else:
                out += self._say(customer_id, result.customer_reasons[0], now)
            return out

        if result.status == "partial":
            return self._say(customer_id, result.customer_reasons[0], now)

        if result.status == "flagged":
            for r in result.rm_reasons:
                self._add_rm_reason(customer_id, r)

        remaining = self._pending(customer_id, product)
        case = self.store.get_case(customer_id)
        if not remaining and product.form_mode == "chat" and self._form_needed(case):
            self.store.update_case(customer_id, state="form")
            return out + self._ask_form(self.store.get_case(customer_id), now,
                                        f"Got your {req.name}. Just a couple of questions to finish.")
        if remaining or self._form_needed(case):
            return self._say(customer_id, f"Got your {req.name}. " + self._checklist_text(customer_id), now)
        return out + await self._complete(customer_id, now)

    async def _complete(self, customer_id: str, now: datetime) -> list[Outbound]:
        case = self.store.get_case(customer_id)
        product = self._product(case)
        docs = [d for d in self.store.documents(customer_id) if d.status in ("accepted", "flagged")]
        dob = next((d.data.get("date_of_birth") for d in docs if d.data.get("date_of_birth")), None)
        income = next((d.data.get("net_monthly_income") for d in docs if d.data.get("net_monthly_income")), None)
        for issue in check_eligibility(product.eligibility, dob=dob, monthly_income=income, today=now.date()):
            self._add_rm_reason(customer_id, f"Eligibility: {issue}")
        for issue in self._cross_check(case, docs):
            self._add_rm_reason(customer_id, f"Mismatch: {issue}")
        self._settle_form(case, now)  # answers plus what the CRM, chat and documents gave

        case = self.store.get_case(customer_id)
        self.store.update_case(customer_id, state="done", completed_at=now)
        out = self._say(customer_id, "That's everything, thank you! Your documents are with our team now. "
                                     f"{self.config_for(case).client.rm_name_cap} will update you on next steps.", now)
        if case.rm_reasons:
            self.store.update_case(customer_id, stage="needs_rm")
            out.append(Outbound("rm", f"Needs review: {self._who(case)} ({product.name}) - documents complete, "
                                      f"but: " + "; ".join(case.rm_reasons), customer_id, kind="alert"))
        elif self.delivery_enabled:
            self.store.update_case(customer_id, stage="ready")
            self.store.log(customer_id, "system", "ready", "All requirements met - ready for delivery", now)
            out.append(Outbound("rm", f"Ready for delivery: {self._who(case)} ({product.name}) - all documents "
                                      "collected and validated.", customer_id, kind="alert"))
        else:
            self.store.update_case(customer_id, stage="complete")
            self.store.log(customer_id, "system", "handoff", "Documents complete - moved to credit", now)
            out.append(Outbound("rm", f"Moved to credit: {self._who(case)} ({product.name}) - all documents "
                                      "collected and validated.", customer_id, kind="alert"))
        return out

    def _cross_check(self, case: Case, docs) -> list[str]:
        """Form answers vs. values read from the documents. Mismatches go to the RM."""
        issues = []
        form = case.form_data or {}
        for f in self._product(case).form_fields:
            if not f.verify_against or form.get(f.id) in (None, ""):
                continue
            doc_value = next((d.data.get(f.verify_against) for d in docs if d.data.get(f.verify_against)), None)
            if doc_value is None:
                continue
            declared = form[f.id]
            if f.type == "number":
                ok = abs(float(declared) - float(doc_value)) <= f.tolerance * max(abs(float(doc_value)), 1)
            elif f.verify_against in ("full_name", "business_name", "employer_name"):
                ok = name_similarity(str(declared), str(doc_value)) >= self.cfg.validation.name_match_threshold
            else:
                norm = lambda v: re.sub(r"[\s-]", "", str(v)).upper()
                ok = norm(declared) == norm(doc_value)
            if not ok:
                show = lambda v: f"{float(v):,.0f}" if f.type == "number" else str(v)
                issues.append(f"Form says {f.label} = {show(declared)}, document shows {show(doc_value)}.")
        return issues

    def document_summary(self, customer_id: str) -> tuple[list[str], list[str]]:
        """(received, still pending) document names for the case's product."""
        case = self.store.get_case(customer_id)
        if not case or not case.product_id:
            return [], []
        pending = self._pending(customer_id, self._product(case))
        received = [r.name for r in self._product(case).documents if r not in pending]
        return received, [r.name for r in pending]

    def progress(self, case: Case) -> dict:
        """Where the customer is in the flow, and each document's status: the web chat's side panel,
        Telegram /status and the console use it."""
        eng, cid = self, case.customer_id
        product = eng.product(case)
        cfg = eng.config_for(case)
        docs, documents, more = eng.store.documents(cid), [], False
        if product:
            latest = {d.requirement_id: d for d in docs if d.requirement_id}  # the last attempt per requirement
            pending = {r.id for r in eng._pending(cid, product)}
            for r in product.documents_for(case.profile):
                d = latest.get(r.id)
                if r.id not in pending:
                    status, note = ("checking", "Received - being checked") if d and d.status == "flagged" \
                        else ("received", "Received")
                elif d and d.status == "partial":
                    status, note = "partial", (d.reasons or ["More pages or months needed"])[0]
                elif d and d.status == "rejected":
                    status, note = "resend", (d.reasons or ["Please send it again"])[0]
                else:
                    status, note = "pending", "Pending"
                documents.append({"name": r.name, "status": status, "note": note})
            more = bool(product.missing_applicant_field(case.profile) and any(r.when for r in product.documents))
        received = sum(d["status"] in ("received", "checking") for d in documents)
        chat_form = bool(product and product.form_mode == "chat")
        form_applies = bool(product and product.form_fields and (eng.form_url or chat_form))

        steps = []  # (label, done, detail, url)
        if case.origin != "crm":
            steps.append(("Choose your loan", bool(product), product.name if product else "", None))
        if case.consent_at or case.state == "consent":
            steps.append(("Agree to continue", bool(case.consent_at), "", None))
        steps.append(("Your details", case.state in ("form", "collecting", "done"), case.full_name or "", None))
        if form_applies:
            status = eng.form_status(case)
            have, total = sum(1 for _, _, src in status if src), len(status)
            done = bool(case.form_submitted_at) or have == total
            if chat_form:
                steps.append(("Application questions", done, f"{have} of {total} answered", None))
            else:
                open_form = eng._form_needed(case) and case.state in ("collecting", "done")
                steps.append(("Application form", done, "Submitted" if done else "About 2 minutes",
                              eng.form_url(cid) if open_form else None))
        steps.append(("Documents", bool(documents) and received == len(documents) and not more,
                      f"{received} of {len(documents)} received" + (" (more may follow)" if more else ""), None))
        review = {"delivered": "Sent to " + cfg.client.name, "complete": "Complete",
                  "needs_rm": "Your relationship manager is reviewing it", "delivering": "Sending",
                  "ready": "Being reviewed"}.get(case.stage, "")
        steps.append(("Review and submission", case.stage in ("delivered", "complete"), review, None))

        out, current_found = [], False
        for label, done, detail, url in steps:
            status = "done" if done else ("todo" if current_found else "current")
            current_found = current_found or not done
            out.append({"label": label, "status": status, "detail": detail} | ({"url": url} if url else {}))
        return {"application_no": case.application_no, "urid": case.urid,
                "product": product.name if product else None, "steps": out, "documents": documents,
                "more_documents": more, "opted_out": bool(case.opted_out_at)}

    def waiting_for(self, case: Case) -> str:
        """What the case needs next, in a few words, for the RM."""
        if not case.bound:
            return "The customer to open their link"
        if case.opted_out_at:
            return "Nothing: the customer opted out (STOP)"
        product = self.product(case)
        state = case.state
        if state == "consent":
            return "The customer to agree to the terms"
        if state == "choose_product":
            return "The customer to choose a product"
        if state == "ask_name":
            return "The customer's full name"
        if state == "ask_profile" and product and (f := product.missing_applicant_field(case.profile)):
            return f"An answer: {f.question}"
        if state == "form":
            todo = self._form_now(case)
            return f"An answer: {todo[0].label}" if todo else "The customer's answers"
        if state == "collecting" and product:
            pending = [r.name for r in self._pending(case.customer_id, product)]
            if self._form_needed(case) and product.form_mode == "page":
                pending = ["Application form"] + pending
            return ("Documents: " + ", ".join(pending)) if pending else "Nothing: checking what was sent"
        return {"needs_rm": "You: review the flags, then deliver or hand back", "ready": "Delivery to the receiving system",
                "delivering": "The receiving system's acknowledgement", "delivered": "Nothing: delivered",
                "complete": "Nothing: moved to credit", "closed": "Nothing: closed"}.get(case.stage, "The customer")
