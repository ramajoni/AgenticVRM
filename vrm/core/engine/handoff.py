"""Bringing in a person. Escalation sends the RM an alert with a brief (bot to human); the RM can take
over the conversation and hand it back (human to human).
"""
from __future__ import annotations

from datetime import datetime

from vrm.core.engine.base import Outbound
from vrm.core.store import Case


class HandoffMixin:
    """Bringing in a person: escalation, the handoff brief, takeover and hand back."""

    def _escalate(self, customer_id: str, reason: str, now: datetime) -> list[Outbound]:
        case = self.store.get_case(customer_id)
        self._add_rm_reason(customer_id, reason)
        self.store.update_case(customer_id, stage="needs_rm")
        self.store.log(customer_id, "system", "escalation", reason, now)
        return [Outbound("rm", f"Needs you: {self._who(case)} - {reason}\n{self.brief(case, reasons=False)}",
                         customer_id, kind="alert")]

    def brief(self, case: Case, *, reasons: bool = True) -> str:
        """A few lines for the RM taking over: who and what, documents in and still needed, points to review, and
        the customer's last words with the channel they used."""
        from vrm.channels.style import NAMES
        product = self.product(case)
        lines = [" · ".join(x for x in (self._who(case), product.name if product else None,
                                        case.application_no or case.urid) if x)]
        if product:
            applicable = product.documents_for(case.profile)
            pending = [r.name for r in self._pending(case.customer_id, product)]
            done = [r.name for r in applicable if r.name not in pending]
            lines.append(f"Documents: {len(done)} of {len(applicable)} in" + (f" ({', '.join(done)})" if done else "")
                         + "." + (f" Still needed: {', '.join(pending)}." if pending else ""))
        if reasons and case.rm_reasons:
            lines.append("To review: " + "; ".join(case.rm_reasons))
        last = next((r for r in reversed(self.store.timeline(case.customer_id)) if r["direction"] == "in"), None)
        if last:
            where = NAMES.get((case.last_address or case.customer_id).split(":", 1)[0], "chat")
            lines.append(f'Last from the customer (on {where}): "{last["text"][:160]}"')
        return "\n".join(lines)

    def take_over(self, customer_id: str, rm: str, now: datetime | None = None) -> list[Outbound]:
        """The RM talks with the customer directly. Until the conversation is handed back, the Virtual RM does not
        answer the customer's messages (they go to the RM) and sends no reminders; documents are still checked."""
        case = self.store.get_case(customer_id)
        now = now or self.clock()
        if case.rm_handler == rm:
            return []
        previous = case.rm_handler
        self.store.update_case(customer_id, rm_handler=rm)
        self.store.log(customer_id, "system", "takeover",
                       f"{rm} took over the conversation" + (f" from {previous}" if previous else "")
                       + "; the Virtual RM is paused", now)
        client = self.config_for(case).client.name
        return self._say(case.customer_id, f"{rm} from {client} has joined this chat. You're talking with a person "
                                           "now.", now)

    def hand_back(self, customer_id: str, rm: str, now: datetime | None = None) -> list[Outbound]:
        """The RM hands the conversation back to the Virtual RM, which carries on where it was."""
        case = self.store.get_case(customer_id)
        now = now or self.clock()
        if not case.rm_handler:
            return []
        fields = {"rm_handler": None, "nudge_count": 0, "last_nudge_at": None}
        if case.stage == "needs_rm" and case.state != "done":
            fields["stage"] = "collecting"  # points to review stay on the case for the end
        self.store.update_case(customer_id, **fields)
        self.store.log(customer_id, "system", "handback", f"{rm} handed the conversation back to the Virtual RM", now)
        text = f"{rm} has handed you back to me, the Virtual RM."
        product = self.product(case)
        if product and case.state == "collecting" and self._pending(case.customer_id, product):
            text += " " + self._checklist_text(case.customer_id)
        return self._say(case.customer_id, text, now)
