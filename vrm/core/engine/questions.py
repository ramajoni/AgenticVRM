"""Questions for the applicant: the facts that decide which documents apply (salaried or
self-employed), and the application questions, asked in chat or as a form page. Values already
known (from the CRM, the chat or the documents) are never asked again.
"""
from __future__ import annotations

from datetime import datetime

from vrm.core import doc_guide, forms
from vrm.core.config import ApplicantField
from vrm.core.engine.base import Outbound, QUESTION_WORDS
from vrm.core.store import Case


class QuestionsMixin:
    """Who the applicant is, and the application questions (in chat or as a form)."""

    def _ask_profile(self, case: Case, now: datetime, prefix: str = "") -> list[Outbound]:
        field_ = self.product(case).missing_applicant_field(case.profile)
        question = field_.question[:1].lower() + field_.question[1:] if prefix.endswith(",") else field_.question
        return self._say(case.customer_id, f"{prefix} {question}".strip(), now,
                         options=[(label, value) for value, label in field_.options.items()])

    def _after_identity(self, case: Case, now: datetime, prefix: str = "") -> list[Outbound]:
        """Once the product and name are known: ask any missing applicant facts, then show the checklist."""
        product = self.product(case)
        if product and product.missing_applicant_field(case.profile):
            self.store.update_case(case.customer_id, state="ask_profile", stage="collecting")
            return self._ask_profile(self.store.get_case(case.customer_id), now, prefix)
        self.store.update_case(case.customer_id, state="collecting", stage="collecting")
        case = self.store.get_case(case.customer_id)
        if product and product.form_mode == "chat" and self.form_to_ask(case, now_only=True):
            self.store.update_case(case.customer_id, state="form")
            intro = "A few quick questions about your application first, then the documents."
            return self._ask_form(self.store.get_case(case.customer_id), now, f"{prefix} {intro}".strip())
        return self._say(case.customer_id, f"{prefix} {self._checklist_text(case.customer_id)}".strip(), now)

    async def _answer_profile(self, case: Case, answer: str, now: datetime, *, typed: bool = False) -> list[Outbound]:
        field_: ApplicantField = self.product(case).missing_applicant_field(case.profile)
        text = answer.strip().lower()
        options = list(field_.options.items())
        value = next((v for i, (v, label) in enumerate(options, 1)
                      if text in (v.lower(), label.lower(), str(i))), None)
        if value is None and typed:  # not an answer: a question. Answer it, then ask again.
            cfg = self.config_for(case)
            turn = await self._converse(case.customer_id, answer)
            reply = self._say(case.customer_id, turn.reply if turn else self._unavailable(cfg), now)
            extra = [] if turn else self._ai_down_alert(case.customer_id, answer)
            if turn and turn.wants_human:
                extra = self._escalate(case.customer_id, turn.human_reason or "Customer asked for a person.", now)
            return reply + self._ask_profile(self.store.get_case(case.customer_id), now, "Meanwhile,") + extra
        if value is None:
            return self._ask_profile(case, now)
        profile = dict(case.profile) | {field_.id: value}
        self.store.update_case(case.customer_id, profile=profile)
        self.store.log(case.customer_id, "system", "profile", f"{field_.id}: {field_.options[value]}", now)
        return self._after_identity(self.store.get_case(case.customer_id), now, prefix="Thanks.")

    def _known_value(self, case: Case, f, docs) -> object:
        """A value the application already has for a form field: from the CRM or the chat (case data or applicant
        facts), or from an accepted document. None if it has to be asked."""
        attr = f.prefill or (f.id if f.id in ("full_name", "email", "phone", "application_no") else None)
        value = getattr(case, attr, None) if attr else None
        if attr == "phone" and value:
            value = str(value)[-10:]
        if value in (None, "") and f.id in case.profile:
            value = case.profile[f.id]
            if f.type == "choice" and f.options and value not in f.options:
                value = None
        if value in (None, "") and f.verify_against:
            value = next((d.data.get(f.verify_against) for d in docs if d.data.get(f.verify_against)), None)
        return None if value in (None, "") or f.type == "consent" else value

    def form_status(self, case: Case) -> list[tuple]:
        """Each form field that applies to this applicant: (field, value, source), source being "answer" (the customer
        gave it), "known" (CRM, chat or a document) or "" (still to ask)."""
        product = self.product(case)
        if not product:
            return []
        answers = case.form_data or {}
        docs = [d for d in self.store.documents(case.customer_id) if d.status in ("accepted", "flagged")]
        out = []
        for f in product.form_fields_for(case.profile):
            if f.id in answers:
                out.append((f, answers[f.id], "answer"))
            elif not f.ask_if_known and (v := self._known_value(case, f, docs)) is not None:
                out.append((f, v, "known"))
            else:
                out.append((f, None, ""))
        return out

    def form_to_ask(self, case: Case, *, now_only: bool = False) -> list:
        """Fields still to ask. now_only leaves out those a pending document will answer (e.g. the date of birth
        on the PAN card): they are asked only if the document does not give them."""
        todo = [f for f, _, src in self.form_status(case) if not src]
        if now_only and todo:
            pending = self._pending(case.customer_id, self._product(case))
            todo = [f for f in todo if not (f.verify_against and
                                            any(f.verify_against in r.required_fields for r in pending))]
        return todo

    def _form_now(self, case: Case) -> list:
        return self.form_to_ask(case, now_only=bool(self._pending(case.customer_id, self._product(case))))

    def _settle_form(self, case: Case, now: datetime) -> None:
        """Nothing left to ask: record the answers together with what was already known."""
        if case.form_submitted_at or not self.product(case) or not self._product(case).form_fields \
                or self.form_to_ask(case):
            return
        values = {f.id: v for f, v, src in self.form_status(case) if src}
        self.store.update_case(case.customer_id, form_data=values, form_submitted_at=now)

    def _ask_form(self, case: Case, now: datetime, prefix: str = "") -> list[Outbound]:
        todo = self._form_now(case)
        f = todo[0]
        answered = len(case.form_data or {})
        count = f"Question {answered + 1} of {answered + len(todo)}"
        text = f"{prefix}\n\n{count}\n{forms.question_for(f)}" if prefix else f"{count}\n{forms.question_for(f)}"
        return self._say(case.customer_id, text, now, options=forms.chat_options(f))

    async def _answer_form(self, case: Case, answer: str, now: datetime, *, typed: bool = False) -> list[Outbound]:
        todo = self._form_now(case)
        if not todo:
            return await self._form_round_done(case, now)
        f = todo[0]
        value, error = forms.parse_chat_answer(f, answer, now.date())
        if error:
            words = answer.strip().lower().split()
            asks = answer.strip().endswith("?") or (words and words[0] in QUESTION_WORDS) \
                or doc_guide.answer(self, case, answer) is not None  # "I don't have a salary slip"
            if typed and asks:
                cfg = self.config_for(case)  # not an answer: a question. Answer it, then ask again.
                turn = await self._converse(case.customer_id, answer)
                reply = self._say(case.customer_id, turn.reply if turn else self._unavailable(cfg), now)
                extra = [] if turn else self._ai_down_alert(case.customer_id, answer)
                if turn and turn.wants_human:
                    extra = self._escalate(case.customer_id, turn.human_reason or "Customer asked for a person.", now)
                return reply + self._ask_form(self.store.get_case(case.customer_id), now,
                                              "Meanwhile, back to your application.") + extra
            return self._ask_form(case, now, error)
        self.store.update_case(case.customer_id, form_data=dict(case.form_data or {}) | {f.id: value})
        case = self.store.get_case(case.customer_id)
        if self._form_now(case):
            return self._ask_form(case, now, "Thanks.")
        return await self._form_round_done(case, now)

    async def _form_round_done(self, case: Case, now: datetime) -> list[Outbound]:
        """No more questions for now: the documents next, or finish."""
        self.store.update_case(case.customer_id, state="collecting")
        case = self.store.get_case(case.customer_id)
        if not self.form_to_ask(case):
            self._settle_form(case, now)
            self.store.log(case.customer_id, "in", "form", "Application details given in chat", now)
        if self._pending(case.customer_id, self._product(case)):
            return self._say(case.customer_id, "Thanks, that's all my questions for now. "
                             + self._checklist_text(case.customer_id), now)
        return await self._complete(case.customer_id, now)

    def form_prefill(self, customer_id: str) -> dict:
        """The form page's starting values: answers so far plus everything the application already knows."""
        case = self.store.get_case(customer_id)
        values = dict(case.form_data or {})
        values |= {f.id: v for f, v, src in self.form_status(case) if src == "known" and not values.get(f.id)}
        docs = [d for d in self.store.documents(customer_id) if d.status in ("accepted", "flagged")]
        for f in self._product(case).form_fields:  # fields asked anyway (ask_if_known) still show what is known
            if not values.get(f.id) and (v := self._known_value(case, f, docs)) is not None:
                values[f.id] = v
        return values

    async def submit_form(self, customer_id: str, values: dict) -> list[Outbound]:
        """Called with server-validated values from the A2UI form (the fields this applicant was asked)."""
        case = self.store.get_case(customer_id)
        now = self.clock()
        known = {f.id: v for f, v, src in self.form_status(case) if src}
        self.store.update_case(customer_id, form_data=known | values, form_submitted_at=now)
        self._touch(case, now)
        self.store.log(customer_id, "in", "form", "Application form submitted", now)
        if self._pending(customer_id, self._product(case)):
            return self._say(customer_id, "Thanks, I have your application details. "
                             + self._checklist_text(customer_id), now)
        return await self._complete(customer_id, now)

    def _form_needed(self, case: Case) -> bool:
        """Questions remain for this applicant (page mode also needs the form page to be on)."""
        product = self.product(case)
        if not product or not product.form_fields or case.form_submitted_at:
            return False
        if product.form_mode == "page" and not self.form_url:
            return False
        return bool(self.form_to_ask(case))
