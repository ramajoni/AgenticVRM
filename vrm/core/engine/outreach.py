"""The Virtual RM writing first: the first message to a new lead, calls (and the message after one),
reminders when a customer goes quiet, and the RM's daily briefing.
"""
from __future__ import annotations

import logging
from datetime import timedelta

from vrm.core.engine.base import Outbound

log = logging.getLogger(__name__)


class OutreachMixin:
    """First contact, calls, reminders and the RM's briefing."""

    def outreach(self, customer_id: str, *, after_call: bool = False) -> list[Outbound]:
        """The first written message to a CRM customer.

        The name is asked again when the product is known: the CRM spelling is often not the PAN spelling,
        and a reply also opens WhatsApp's 24-hour window for the checklist and form link.
        """
        now = self.clock()
        case = self.store.get_case(customer_id)
        first = case.display_name.split()[0] if case.display_name and case.display_name.split() else ""
        hello = (f"Hi{' ' + first if first else ''}, I'm the Virtual RM at {self.cfg.client.name}, "
                 f"working with {self.cfg.client.rm_name}.")
        hello += " Thank you for speaking with me just now." if after_call else ""
        product = self.product(case)
        if product:
            text = (f"{hello} Thank you for your interest in our {product.name}. I'll help you get your documents "
                    "in. To begin, please reply with your full name exactly as on your PAN card.")
            options, about = [], f"our {product.name}"
        else:
            text = (f"{hello} Thank you for your interest. I'll help you get your documents in. "
                    "Which product are you interested in?")
            options, about = [(p.name, pid) for pid, p in self.config_for(case).products.items()], "our loans"
        msg = self._say(customer_id, text, now, options=options, kind="outreach")[0]
        msg.kind, msg.template_params = "outreach", [first or "there", about]
        return [msg]

    def record_call(self, customer_id: str, *, status: str, duration: float | None = None,
                    transcript: list[tuple[str, str]] | None = None, variables: dict | None = None,
                    failure_reason: str | None = None, sent: dict | None = None,
                    summary_key: str | None = None) -> list[Outbound]:
        """The result of an outbound voice call: put it on the timeline, then follow up in writing.

        transcript: (role, text) pairs, role "user" or "agent". variables: the agent's final variables;
        sent: the variables the call started with; only values the agent added or changed become notes.
        variables[summary_key] is logged as the call summary; `needs_rm` (truthy) with `needs_rm_reason`
        escalates. A call does not open WhatsApp's 24-hour window, so last_customer_at is left alone and
        the follow-up still goes as a template.
        """
        now = self.clock()
        if not self.store.get_case(customer_id):
            return []
        self.store.update_case(customer_id, voice_attempt_id=None)
        out: list[Outbound] = []
        spoke = status == "connected" and any(role == "user" and text.strip() for role, text in transcript or [])
        if status == "connected" and not spoke:
            self.store.log(customer_id, "system", "call",
                           f"Voice call picked up but the customer did not speak ({round(duration or 0)}s)", now)
            summary = (variables or {}).get(summary_key) if summary_key else None
            if summary:  # e.g. the agent noticing voicemail
                self.store.log(customer_id, "system", "call", f"Call summary: {summary}", now)
            return self._after_call_message(customer_id, spoke=False)
        if status == "connected":
            self.store.log(customer_id, "system", "call", f"Voice call connected ({round(duration or 0)}s)", now)
            for role, text in transcript or []:
                self.store.log(customer_id, "in" if role == "user" else "out", "call", text, now)
            summary = (variables or {}).get(summary_key) if summary_key else None
            if summary:
                self.store.log(customer_id, "system", "call", f"Call summary: {summary}", now)
            skip = {"needs_rm", "needs_rm_reason", summary_key}
            notes = {k: v for k, v in (variables or {}).items()
                     if k not in skip and v not in (None, "", []) and (sent or {}).get(k) != v}
            if notes:
                self.store.log(customer_id, "system", "call",
                               "Call notes: " + "; ".join(f"{k}: {v}" for k, v in notes.items()), now)
            confirmed = (variables or {}).get("whatsapp_number")
            if confirmed and confirmed != (sent or {}).get("whatsapp_number"):
                from vrm.integrations.crm import normalize_phone
                number = normalize_phone(str(confirmed), self.cfg.crm.default_country_code)
                if number:
                    self.store.update_case(customer_id, whatsapp=number)
                    self.store.log(customer_id, "system", "call", f"WhatsApp number confirmed on the call: +{number}", now)
            if (variables or {}).get("needs_rm"):
                out += self._escalate(customer_id, (variables or {}).get("needs_rm_reason")
                                      or "Asked for the RM on the voice call.", now)
        else:
            reason = f": {failure_reason}" if failure_reason else ""
            self.store.log(customer_id, "system", "call", f"Voice call {status.replace('_', ' ')}{reason}", now)
        return self._after_call_message(customer_id, spoke) + out

    def _after_call_message(self, customer_id: str, spoke: bool) -> list[Outbound]:
        """What to write after a call. A new outreach lead gets the welcome; a customer mid-conversation gets
        thanks plus the question their case is waiting on; an unbound case gets nothing (no chat to write to)."""
        case = self.store.get_case(customer_id)
        if not case.bound:
            return []
        if case.origin == "crm" and not case.customer_has_replied:
            return self.outreach(customer_id, after_call=spoke)
        now = self.clock()
        if not spoke:
            return self._say(customer_id, "We tried to call you just now. You can carry on here whenever it suits you.", now)
        return self._say(customer_id, "Thank you for speaking with me just now.", now) + self._resume(case, now, log=False)

    async def due_nudges(self) -> list[Outbound]:
        n = self.cfg.nudge
        if not n.enabled:
            return []
        now = self.clock()
        start, end = n.allowed_hours
        if not (start <= now.hour < end):
            return []
        out: list[Outbound] = []
        idle = timedelta(minutes=n.idle_minutes)
        for case in self.store.all_cases():
            if case.stage not in ("new", "collecting") or not case.bound or case.opted_out_at or case.rm_handler:
                continue  # unbound: no chat to write to yet; opted out: the customer asked us to stop
            last_touch = max(filter(None, [case.last_customer_at, case.last_nudge_at]))
            if now - last_touch < idle:
                continue
            if case.nudge_count >= n.max_nudges:
                out += self._escalate(case.customer_id, f"No response after {case.nudge_count} reminders.", now)
                continue
            ctx = self._context(case.customer_id) | {"nudge_number": case.nudge_count + 1}
            try:
                text = await self.llm.nudge(ctx)
            except Exception:
                log.exception("nudge generation failed for %s", case.customer_id)
                continue
            self.store.update_case(case.customer_id, nudge_count=case.nudge_count + 1, last_nudge_at=now)
            msg = self._say(case.customer_id, text, now, kind="nudge")[0]
            first = (case.full_name or case.display_name or "there").split()[0]
            msg.kind, msg.template_params = "nudge", [first, ", ".join(ctx.get("documents_pending", [])) or "your documents"]
            out.append(msg)
        return out

    def briefing(self) -> str:
        cases = self.store.all_cases()
        moved = [c for c in cases if c.stage == "complete"]
        need = [c for c in cases if c.stage == "needs_rm"]
        open_ = [c for c in cases if c.stage in ("new", "collecting")]
        lines = [f"Good morning, {self.cfg.client.rm_name}.",
                 f"{len(moved)} case(s) complete and moved to credit. {len(need)} need you. "
                 f"{len(open_)} still collecting.", ""]
        for i, c in enumerate(need, 1):
            lines.append(f"{i}. {self._who(c)} - {self._product_name(c)}")
            lines += [f"   - {r}" for r in c.rm_reasons]
        if open_:
            lines += ["", "Still collecting:"]
            for c in open_:
                pending = [r.name for r in self._pending(c.customer_id, self._product(c))] if c.product_id else []
                lines.append(f"- {self._who(c)}: waiting on {', '.join(pending) or 'product choice'} "
                             f"({c.nudge_count} nudge(s))")
        if moved:
            lines += ["", "Moved to credit:"] + [f"- {self._who(c)} - {self._product_name(c)}" for c in moved]
        return "\n".join(lines)
