"""The conversation: a customer's message, button or file arrives and the Engine decides what comes
next. Questions are answered from the document guide or by the AI, within the case's facts.
"""
from __future__ import annotations

import logging

from vrm.core import doc_guide
from vrm.core.config import ClientConfig
from vrm.core.engine.base import OPT_IN_WORDS, OPT_OUT_WORDS, Outbound
from vrm.core.llm import CustomerTurn

log = logging.getLogger(__name__)


class ConversationMixin:
    """What happens when the customer writes, presses a button or sends a file."""

    async def on_choice(self, customer_id: str, value: str) -> list[Outbound]:
        self._arrived(customer_id)
        return self._via(customer_id, await self._on_choice(customer_id, value))

    async def on_text(self, customer_id: str, text: str, *, kind: str = "text") -> list[Outbound]:
        self._arrived(customer_id)
        return self._via(customer_id, await self._on_text(customer_id, text, kind=kind))

    async def on_file(self, customer_id: str, data: bytes, media_type: str, filename: str = "") -> list[Outbound]:
        self._arrived(customer_id)
        return self._via(customer_id, await self._on_file(customer_id, data, media_type, filename))

    async def _on_choice(self, customer_id: str, value: str) -> list[Outbound]:
        case = self.store.get_case(customer_id)
        if not case:
            return []
        now = self.clock()
        if case.state == "consent" and value in ("consent:yes", "consent:no"):
            self._touch(case, now)
            self.store.log(customer_id, "in", "choice", "I agree" if value == "consent:yes" else "No, thanks", now)
            return self._consent(case, value == "consent:yes", now)
        if case.state == "ask_profile":
            self._touch(case, now)
            return await self._answer_profile(case, value, now)
        if case.state == "form":
            self._touch(case, now)
            return await self._answer_form(case, value, now)
        cfg = self.config_for(case)
        if case.state != "choose_product" or value not in cfg.products:
            return []
        self._touch(case, now)
        self.store.update_case(customer_id, product_id=value, state="ask_name")
        return self._say(customer_id, f"{cfg.products[value].name}, got it. "
                                      "What is your full name, exactly as on your PAN card?", now)

    async def _on_text(self, customer_id: str, text: str, *, kind: str = "text") -> list[Outbound]:
        """kind="voice" when the text is a transcribed voice note (shown as such to the RM)."""
        case = self.store.get_case(customer_id)
        if not case:
            return await self.on_start(customer_id, None)
        now = self.clock()
        self.store.log(customer_id, "in", kind, text, now)
        self._touch(case, now)

        word = text.strip().lower().rstrip(".!")
        if word in OPT_OUT_WORDS:
            return self.opt_out(customer_id, now)
        if case.opted_out_at and word in OPT_IN_WORDS:
            return self.opt_in(case, now)
        if case.rm_handler:  # human to human: the RM has the conversation, so the Virtual RM stays quiet
            return [Outbound("rm", f"{self._who(case)} (live chat with {case.rm_handler}): {text}", customer_id,
                             kind="relay")]
        if case.state == "consent":
            if word in ("yes", "i agree", "agree", "ok", "okay", "y"):
                return self._consent(case, True, now)
            if word in ("no", "n", "no thanks", "no, thanks"):
                return self._consent(case, False, now)
            return self._resume(case, now, log=False)
        if case.state == "ask_profile":
            return await self._answer_profile(case, text, now, typed=True)
        if case.state == "form":
            return await self._answer_form(case, text, now, typed=True)

        cfg = self.config_for(case)
        if case.state == "choose_product":
            answer = text.strip().lower().rstrip(".")
            ids = list(cfg.products)
            match = next((pid for i, pid in enumerate(ids, 1)
                          if answer in (pid, cfg.products[pid].name.lower(), str(i))), None)
            if match:
                return await self.on_choice(customer_id, match)
            # Not a product choice: a question about products. Answer from the knowledge base, then re-offer.
            options = [(p.name, pid) for pid, p in cfg.products.items()]
            turn = await self._converse(customer_id, text)
            if turn is None:
                return self._say(customer_id, self._unavailable(cfg), now, options=options)
            out = self._say(customer_id, turn.reply, now, options=options)
            if turn.wants_human:
                out += self._escalate(customer_id, turn.human_reason or "Customer asked for a person.", now)
            return out

        if case.state == "ask_name":
            name = " ".join(text.split())
            self.store.update_case(customer_id, full_name=name)
            return self._after_identity(self.store.get_case(customer_id), now, prefix=f"Thanks, {name.split()[0]}.")

        # Free text while collecting or after completion: let the model answer within the case facts.
        turn = await self._converse(customer_id, text)
        if turn is None:
            return self._say(customer_id, self._unavailable(cfg), now) + self._ai_down_alert(customer_id, text)
        out = self._say(customer_id, turn.reply, now)
        if turn.wants_human:
            out += self._escalate(customer_id, turn.human_reason or "Customer asked for a person.", now)
        return out

    async def _converse(self, customer_id: str, text: str):
        """The answer to a customer's question: a document question is answered from the configuration (why it is
        needed, what else is accepted, format, months, privacy, what is pending, what happens next); anything else
        goes to the model. None if the model could not be reached (the customer still gets a reply)."""
        case = self.store.get_case(customer_id)
        ready = doc_guide.answer(self, case, text) if case else None
        if ready:
            reply, human_reason = ready
            self.store.log(customer_id, "system", "answer", "Answered from the document guide", self.clock())
            return CustomerTurn(reply=reply, wants_human=bool(human_reason), human_reason=human_reason)
        try:
            return await self.llm.converse(self._context(customer_id), self._history(customer_id), text)
        except Exception:
            log.exception("conversation failed for %s", customer_id)
            self.store.log(customer_id, "system", "error", "Could not answer: the AI service was unavailable",
                           self.clock())
            return None

    @staticmethod
    def _unavailable(cfg: ClientConfig) -> str:
        return f"Sorry, I can't answer that just now. {cfg.client.rm_name_cap} will get back to you on it."

    def _ai_down_alert(self, customer_id: str, question: str) -> list[Outbound]:
        case = self.store.get_case(customer_id)
        return [Outbound("rm", f"Unanswered question from {self._who(case)} (AI unavailable): {question[:300]}",
                         customer_id, kind="alert")]

    def _context(self, customer_id: str) -> dict:
        case = self.store.get_case(customer_id)
        ctx = {"customer_name": case.full_name or case.display_name, "stage": case.stage,
               "product_id": case.product_id, "applicant": case.profile,
               "products_offered": [p.name for p in self.config_for(case).products.values()]}
        if case.product_id:
            p = self._product(case)
            docs = self.store.documents(customer_id)
            ctx |= {
                "product": p.name,
                "product_description": p.description,
                "documents_received": [r.name for r in p.documents
                                       if r.id not in {x.id for x in self._pending(customer_id, p)}],
                "documents_pending": [r.name for r in self._pending(customer_id, p)],
                "application_form": ("submitted" if case.form_submitted_at else
                                     "pending" if self._form_needed(case) else "not required"),
                "last_document_issue": next((d.reasons[0] for d in reversed(docs)
                                             if d.status in ("rejected", "partial") and d.reasons), None),
                "support_phone": self.cfg.client.support_phone,
                "documents_guide": doc_guide.guide(p, case.profile),
            }
        return ctx

    def _history(self, customer_id: str, limit: int = 12) -> list[dict]:
        """Recent text turns as alternating user/assistant messages for the Virtual RM agent."""
        rows = [r for r in self.store.timeline(customer_id) if r["direction"] in ("in", "out") and r["text"]]
        rows = rows[-limit - 1:-1]  # exclude the message being answered (passed separately)
        msgs: list[dict] = []
        for r in rows:
            role = "user" if r["direction"] == "in" else "assistant"
            if msgs and msgs[-1]["role"] == role:
                msgs[-1]["content"] += "\n" + r["text"]
            else:
                msgs.append({"role": role, "content": r["text"]})
        while msgs and msgs[0]["role"] != "user":
            msgs.pop(0)
        if msgs and msgs[-1]["role"] == "user":  # converse() appends the new user turn
            msgs.pop()
        return msgs
