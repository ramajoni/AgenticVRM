"""Channel picker: where a message the Virtual RM starts (a reminder, an RM's reply) should go.

Replies to the customer always go back where they wrote. For messages the Virtual RM starts, the picker chooses
among the channels this application is open on (one application can be open on Telegram, the web chat and WhatsApp):
- by default, where the customer last wrote;
- after reminders there went unanswered, the next channel, so a silent channel is not reminded again and again.
With an AI model, the same facts (channels, when the customer last wrote, unanswered reminders, local time, what the
message is) go to the model, which picks one of the allowed channels and says why; anything else falls back to the
rules. Every choice is written on the case timeline with its reason.
"""
from __future__ import annotations

import asyncio
import logging

from vrm.channels.style import NAMES

log = logging.getLogger(__name__)


def _ago(seconds: float) -> str:
    minutes = int(seconds // 60)
    if minutes < 60:
        return f"{max(minutes, 1)} min"
    return f"{minutes // 60} h" if minutes < 48 * 60 else f"{minutes // 1440} days"


class ChannelPicker:
    def __init__(self, engine, dispatcher, llm=None):
        self.engine, self.dispatcher, self.llm = engine, dispatcher, llm

    def candidates(self, case) -> list[str]:
        return [a for a in self.engine.store.addresses(case.customer_id)
                if ":" in a and a.split(":", 1)[0] in self.dispatcher.channels]

    def rules(self, case, addresses: list[str], kind: str) -> tuple[str, str]:
        now = self.engine.clock()
        last = case.last_address if case.last_address in addresses else addresses[0]
        name = lambda a: NAMES.get(a.split(":", 1)[0], a.split(":", 1)[0])  # noqa: E731
        ago = _ago((now - case.last_customer_at).total_seconds())
        unanswered = max(case.nudge_count - 1, 0) if kind == "nudge" else 0  # this reminder is already counted
        if unanswered and len(addresses) > 1:
            choice = addresses[(addresses.index(last) + unanswered) % len(addresses)]
            if choice != last:
                return choice, (f"no reply to {unanswered} reminder{'s' if unanswered > 1 else ''} on {name(last)}, "
                                f"so trying {name(choice)}")
        return last, f"the customer last wrote on {name(last)} ({ago} ago)"

    async def __call__(self, msg) -> str | None:
        case = self.engine.store.get_case(msg.customer_id) if msg.customer_id else None
        if not case or msg.customer_id != case.customer_id:
            return None  # an explicit address (a reply): keep it
        addresses = self.candidates(case)
        if not addresses:
            return None
        choice, reason = self.rules(case, addresses, msg.kind)
        if self.llm and len(addresses) > 1 and self.engine.cfg.channels.style.llm_picker:
            now = self.engine.clock()
            context = {
                "message": "reminder" if msg.kind == "nudge" else "message from the relationship manager",
                "local_time": now.strftime("%H:%M"),
                "customer_last_wrote_minutes_ago": int((now - case.last_customer_at).total_seconds() // 60),
                "unanswered_reminders": max(case.nudge_count - 1, 0) if msg.kind == "nudge" else 0,
                "channels": [{"id": a, "channel": NAMES.get(a.split(":", 1)[0], a), "last_used": a == case.last_address,
                              "reminders_go_by_email_too": a.startswith("wc:") and bool(case.email)} for a in addresses],
                "rule_based_choice": {"id": choice, "reason": reason},
            }
            try:
                picked = await asyncio.wait_for(self.llm.pick_channel(context), timeout=8)
                if isinstance(picked, dict) and picked.get("channel") in addresses and picked.get("reason"):
                    choice, reason = picked["channel"], str(picked["reason"])[:200]
            except Exception as e:
                log.info("channel picker AI unavailable (%s); using the rules", type(e).__name__)
        label = "Reminder" if msg.kind == "nudge" else "RM message"
        self.engine.store.log(case.customer_id, "system", "channel",
                              f"{label} sent on {NAMES.get(choice.split(':', 1)[0], choice)}: {reason}",
                              self.engine.clock())
        return choice
