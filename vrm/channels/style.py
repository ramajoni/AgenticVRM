"""One message, the right form for each channel - the same content and facts, said the way that channel needs.

The engine writes one canonical message (what the web chat shows and the RM sees). Before it is sent, it is shaped
for the channel it goes to:
- web chat, email: as written (email adds its own greeting and footer).
- Telegram: formatting is applied when sending (bullets, italic question numbers).
- WhatsApp: bullets with •, the question number in italics, short lines.
- SMS: one short paragraph, lists run into a sentence, trimmed to the limit with the link kept.
- voice (spoken replies, voice mode): short spoken sentences, no links or symbols, lists said as "A, B and C".

When an AI model is available, longer messages for the chosen channels are rewritten by it, with a strict brief.
Every rewrite is checked: if any link, reference number, amount or date from the original is missing, the rule-based
version is used instead. If the model fails (for example, no credits), it is not asked again for ten minutes.
"""
from __future__ import annotations

import asyncio
import logging
import re
import time
from collections import OrderedDict

log = logging.getLogger(__name__)
URL_RE = re.compile(r"https?://\S+")
ID_RE = re.compile(r"\b(?=[A-Z0-9-]*\d)(?=[A-Z0-9-]*[A-Z])[A-Z0-9][A-Z0-9-]{4,}\b")  # VRM261130-AB12CD, SBI-LN-2026-1
NUM_RE = re.compile(r"\d[\d,]*(?:\.\d+)?")
CAPTION_RE = re.compile(r"Question \d+ of \d+")
NAMES = {"wc": "web chat", "tg": "Telegram", "wa": "WhatsApp", "em": "email", "sms": "SMS", "voice": "voice",
         "ag": "a bot (agent API)"}
GUIDES = {
    "wa": "WhatsApp on a phone: short lines, at most {max} characters, *bold* for the one key point, bullets start "
          "with •, and each link on its own line.",
    "tg": "Telegram: short paragraphs, bullets start with •, at most {max} characters.",
    "em": "Email: complete, polite sentences; keep lists as bullets; no subject, greeting or signature (they are added "
          "separately).",
    "sms": "SMS: one short paragraph, no lists, at most {max} characters, with the link at the end.",
    "voice": "Spoken aloud by a voice assistant: short natural sentences, no lists, symbols or links (say the link is "
             "in the chat), at most {max} characters, numbers kept as digits.",
}


def facts(text: str, *, links: bool = True) -> set[str]:
    """What a rewrite must keep: reference numbers, numbers of 3+ digits (amounts, dates, phone) and links."""
    found = set(ID_RE.findall(text)) | {n.replace(",", "") for n in NUM_RE.findall(URL_RE.sub(" ", text))
                                        if len(n.replace(",", "").replace(".", "")) >= 3}
    return found | (set(URL_RE.findall(text)) if links else set())


def keeps_facts(original: str, rewritten: str, channel: str) -> bool:
    need = facts(original, links=channel != "voice")
    plain = rewritten.replace(",", "")
    return all(f in rewritten or f in plain for f in need)


def _join(items: list[str]) -> str:
    return items[0] if len(items) == 1 else ", ".join(items[:-1]) + " and " + items[-1]


def _blocks(text: str) -> list[tuple[str, object]]:
    blocks: list[tuple[str, object]] = []
    for line in text.split("\n"):
        s = line.strip()
        if not s:
            blocks.append(("gap", ""))
        elif s.startswith("- "):
            if blocks and blocks[-1][0] == "list":
                blocks[-1][1].append(s[2:])  # type: ignore[union-attr]
            else:
                blocks.append(("list", [s[2:]]))
        elif CAPTION_RE.fullmatch(s):
            blocks.append(("cap", s))
        else:
            blocks.append(("p", s))
    return blocks


def _trim(text: str, limit: int) -> str:
    """Whole sentences up to the limit; links are always kept."""
    links = URL_RE.findall(text)
    body = URL_RE.sub("", text).strip()
    out = ""
    for sentence in re.split(r"(?<=[.!?])\s+", body):
        if len(out) + len(sentence) + 1 + sum(len(u) + 1 for u in links) > limit and out:
            break
        out = f"{out} {sentence}".strip()
    return f"{out} {' '.join(links)}".strip()


def rules(text: str, channel: str, limit: int | None = None) -> str:
    """The channel's form, without any AI."""
    if channel in ("wc", "em", "tg", "ag"):  # a bot gets the message as written
        return text
    blocks = _blocks(text)
    if channel == "wa":
        out = []
        for kind, value in blocks:
            if kind == "list":
                out += [f"• {item}" for item in value]  # type: ignore[union-attr]
            elif kind == "cap":
                out.append(f"_{value}_")
            else:
                out.append(str(value))
        return re.sub(r"\n{3,}", "\n\n", "\n".join(out)).strip()
    parts = []
    for kind, value in blocks:
        if kind == "list":
            parts.append(_join(value) + ".")  # type: ignore[arg-type]
        elif kind == "cap" and channel == "voice":
            parts.append(str(value).split(" of ")[0] + ".")
        elif kind == "p":
            parts.append(str(value))
    result = re.sub(r"\s+", " ", " ".join(parts)).replace(":.", ":").strip()
    if channel == "voice":  # a sentence that carries a link is said as one short pointer to it
        said: list[str] = []
        for sentence in re.split(r"(?<=[.!?])\s+", result):
            sentence = "The link is in your chat." if URL_RE.search(sentence) else sentence
            if not (said and sentence == said[-1]):
                said.append(sentence)
        result = " ".join(said).replace("•", "").replace("*", "")
    return _trim(result, limit) if limit and len(result) > limit else result


class ChannelStyle:
    def __init__(self, engine, llm=None, *, cache_size: int = 500, clock=time.time):
        self.engine, self.llm, self.clock = engine, llm, clock
        self.cache: OrderedDict[tuple[str, str], str] = OrderedDict()
        self.cache_size = cache_size
        self.ai_off_until = 0.0

    async def render(self, text: str, channel: str, msg=None) -> str:
        style = self.engine.cfg.channels.style
        limit = style.limits.get(channel)
        base = rules(text, channel, limit)
        if not self.llm or channel not in style.llm_rewrite or len(text) < style.min_length \
                or self.clock() < self.ai_off_until or channel not in GUIDES:
            return base
        key = (channel, text)
        if key in self.cache:
            self.cache.move_to_end(key)
            return self.cache[key]
        try:
            out = await asyncio.wait_for(self.llm.adapt(text, NAMES[channel], GUIDES[channel].format(max=limit or 1200)),
                                         timeout=8)
        except Exception as e:
            log.warning("channel rewrite unavailable (%s); using the rule-based form for 10 minutes", type(e).__name__)
            self.ai_off_until = self.clock() + 600
            return base
        out = (out or "").strip()
        good = out and keeps_facts(text, out, channel) and (not limit or len(out) <= limit * 1.15)
        result = out if good else base
        if not good:
            log.info("channel rewrite for %s dropped a fact or ran long; using the rule-based form", channel)
        self.cache[key] = result
        if len(self.cache) > self.cache_size:
            self.cache.popitem(last=False)
        return result
