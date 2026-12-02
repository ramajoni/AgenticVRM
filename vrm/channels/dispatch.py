"""Routes engine output to the right channel adapter by customer-id prefix."""
from __future__ import annotations

import logging
from dataclasses import replace
from typing import Protocol

from vrm.core.engine import Outbound

log = logging.getLogger(__name__)


class Channel(Protocol):
    prefix: str  # "tg" | "wa" | "em"

    async def send(self, local_id: str, msg: Outbound, *, to_rm: bool) -> None: ...


class Dispatcher:
    def __init__(self, rm_ids: list[str] | None = None, route=None):
        self.channels: dict[str, Channel] = {}
        self.route = route  # route(case id) -> the address the customer last wrote from (Engine.reach)
        self.picker = None  # async picker(msg) -> address | None, for reminders and RM messages (ChannelPicker)
        self.style = None   # async style(text, channel, msg) -> the text shaped for that channel (ChannelStyle)
        self.unopened = None  # async unopened(msg): a message for a link not opened yet, so no chat (FollowUp.relay)
        self.rm_ids = list(rm_ids or [])  # namespaced, e.g. ["tg:12345", "wa:919800000000", "em:anjali@bank.in"]

    def register(self, channel: Channel) -> None:
        self.channels[channel.prefix] = channel

    def is_rm(self, namespaced_id: str) -> bool:
        return namespaced_id in self.rm_ids

    async def deliver(self, messages: list[Outbound]) -> None:
        for m in messages:
            to = m.customer_id
            if m.to == "customer" and to:
                picked = None
                if self.picker and m.kind in ("nudge", "rm"):
                    try:
                        picked = await self.picker(m)
                    except Exception:
                        log.exception("channel picker failed for %s", to)
                to = picked or (self.route(to) if self.route else to)
            targets = [to] if m.to == "customer" else self.rm_ids
            for target in targets:
                if not target or ":" not in target:
                    continue
                prefix, local = target.split(":", 1)
                if prefix == "urid" and m.to == "customer" and self.unopened:
                    try:  # no chat yet: the customer's phone and inbox instead
                        await self.unopened(m)
                    except Exception:
                        log.exception("follow-up for %s failed", target)
                    continue
                channel = self.channels.get(prefix)
                if channel is None:
                    log.warning("no channel registered for %s", target)
                    continue
                out = m
                if m.to == "customer" and self.style:
                    try:
                        out = replace(m, text=await self.style(m.text, prefix, m))
                    except Exception:
                        log.exception("styling for %s failed; sending as written", prefix)
                try:
                    await channel.send(local, out, to_rm=(m.to == "rm"))
                except Exception:
                    log.exception("delivery to %s failed", target)
