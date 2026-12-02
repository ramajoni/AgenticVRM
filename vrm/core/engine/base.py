"""The Engine's foundation: the Outbound message every topic returns, shared word lists, and EngineBase (the
Engine's state, its configuration per case, and small helpers the topic files use)."""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime
from zoneinfo import ZoneInfo

from vrm.core import forms
from vrm.core.config import ClientConfig, parse_config, Product
from vrm.core.llm import LLM
from vrm.core.store import Case, Store

QUESTION_WORDS = {"what", "why", "how", "when", "where", "who", "which", "can", "could", "is", "are",
                  "do", "does", "will", "should", "may"}
CHANNEL_NAMES = {"tg": "Telegram", "wa": "WhatsApp", "em": "email", "wc": "the web chat",
                 "ag": "a bot (agent API)"}
OPT_OUT_WORDS = {"stop", "unsubscribe", "opt out", "optout", "stop messages"}
OPT_IN_WORDS = {"start", "resume", "continue", "opt in"}


class _Blank(dict):
    """format_map helper: an unknown placeholder in a client's template becomes empty instead of failing."""
    def __missing__(self, key):
        return ""


@dataclass
class Outbound:
    """One message the Engine wants sent: to the customer (on the channel they use) or to the RMs."""
    to: str                     # "customer" | "rm"
    text: str
    customer_id: str | None = None
    options: list[tuple[str, str]] = field(default_factory=list)  # (label, value) buttons
    kind: str = "text"          # text | nudge | alert - adapters use it (e.g. WhatsApp 24h templates)
    template_params: list[str] = field(default_factory=list)  # for channels that need pre-approved templates


class EngineBase:
    """The Engine's state, its configuration per case, and small helpers every topic uses."""

    def __init__(self, cfg: ClientConfig, store: Store, llm: LLM, clock=None, form_url=None):
        """customer_id is namespaced by channel: "tg:<chat id>", "wa:<phone>", "em:<address>".

        form_url(customer_id) -> signed link to the A2UI application form. When it is None (no web
        server running) the form is skipped and only documents are collected.
        """
        self.cfg, self.store, self.llm = cfg, store, llm
        self.form_url = form_url
        self.tz = ZoneInfo(cfg.client.timezone)
        self.clock = clock or (lambda: datetime.now(self.tz))
        self.delivery_enabled = False  # set by the delivery service: complete cases become "ready", not "complete"
        self._configs = {cfg.version: cfg}
        if cfg.source:
            store.save_config_version(cfg.version, cfg.source, self.clock())

    def config_for(self, case: Case) -> ClientConfig:
        """The configuration version the case was pinned to when it started (older cases: the current one)."""
        version = case.config_version
        if not version or version == self.cfg.version:
            return self.cfg
        if version not in self._configs:
            content = self.store.config_content(version)
            self._configs[version] = parse_config(content) if content else self.cfg
        return self._configs[version]

    def product(self, case: Case) -> Product | None:
        return self.config_for(case).products.get(case.product_id) if case.product_id else None

    def welcome(self, case: Case, first_name: str | None) -> str:
        """The client's welcome message for this case (or the built-in wording)."""
        cfg, product = self.config_for(case), self.product(case)
        if cfg.client.welcome:
            values = {"greeting": f"Hello {first_name}" if first_name else "Hello", "name": first_name or "there",
                      "client": cfg.client.name, "rm": cfg.client.rm_name,
                      "product": product.name if product else "loan", "ref": case.urid or "",
                      "loan_no": case.application_no or case.urid or "", "documents": self._documents_list(case)}
            text = cfg.client.welcome.format_map(_Blank(values))
            lines = [" ".join(line.split()) for line in text.strip().splitlines()]
            return re.sub(r"\n{3,}", "\n\n", "\n".join(lines))
        return (f"Hi{' ' + first_name if first_name else ''}, I'm the Virtual RM at {cfg.client.name}, working with "
                f"{cfg.client.rm_name}. I'll help you complete your {product.name + ' ' if product else ''}application"
                f" (ref {case.urid}).")

    def _documents_list(self, case: Case) -> str:
        """Bullets of the documents this applicant still owes; a note when more depend on unanswered questions."""
        product = self.product(case)
        if not product:
            return "- The documents for your loan product (I'll confirm which in a moment)"
        lines = [f"- {r.name}" for r in self._pending(case.customer_id, product)]
        if product.missing_applicant_field(case.profile) and any(r.when for r in product.documents):
            lines.append("- A few more, depending on your answers to a quick question")
        return "\n".join(lines)

    @staticmethod
    def phone_of(case: Case) -> str | None:
        """The number to call: stored from the CRM or case API, or the WhatsApp number itself."""
        return case.phone or (case.customer_id[3:] if case.customer_id.startswith("wa:") else None)

    def current_options(self, customer_id: str) -> list[tuple[str, str]]:
        """The answer buttons for the question the case is waiting on (for channels that redraw them)."""
        case = self.store.get_case(customer_id)
        if not case:
            return []
        if case.state == "consent":
            return [("I agree", "consent:yes"), ("No, thanks", "consent:no")]
        if case.state == "choose_product":
            return [(p.name, pid) for pid, p in self.config_for(case).products.items()]
        if case.state == "ask_profile" and self.product(case):
            field_ = self.product(case).missing_applicant_field(case.profile)
            return [(label, value) for value, label in field_.options.items()] if field_ else []
        if case.state == "form" and self.product(case):
            todo = self._form_now(case)
            return forms.chat_options(todo[0]) if todo else []
        return []

    def activate(self, cfg: ClientConfig) -> None:
        """Make a newly published configuration current: new cases use it; cases in flight keep their version."""
        self._configs[cfg.version] = cfg
        if cfg.source:
            self.store.save_config_version(cfg.version, cfg.source, self.clock())
        self.cfg = cfg

    def _add_rm_reason(self, customer_id: str, reason: str) -> None:
        case = self.store.get_case(customer_id)
        if reason not in case.rm_reasons:
            self.store.update_case(customer_id, rm_reasons=case.rm_reasons + [reason])

    def _touch(self, case: Case, now: datetime) -> None:
        # A reply from the customer resets the nudge counter.
        self.store.update_case(case.customer_id, last_customer_at=now, nudge_count=0)

    def _say(self, customer_id: str, text: str, now: datetime, *, options=None, kind="text") -> list[Outbound]:
        self.store.log(customer_id, "out", kind, text, now)
        return [Outbound("customer", text, customer_id, options or [])]

    def _product(self, case: Case) -> Product:
        return self.config_for(case).products[case.product_id]

    def _product_name(self, case: Case) -> str:
        return self._product(case).name if case.product_id else "product not chosen"

    def _who(self, case: Case) -> str:
        return case.full_name or case.display_name or case.urid or case.customer_id

    def _pending(self, customer_id: str, product: Product):
        """Requirements that apply to this applicant (by their profile) and are not yet met."""
        case = self.store.get_case(customer_id)
        done = {d.requirement_id for d in self.store.documents(customer_id) if d.status in ("accepted", "flagged")}
        return [r for r in product.documents_for(case.profile if case else {}) if r.id not in done]

    def _checklist_text(self, customer_id: str) -> str:
        case = self.store.get_case(customer_id)
        pending = self._pending(customer_id, self._product(case))
        form = self._form_needed(case)
        chat = self._product(case).form_mode == "chat"
        if not pending and not form:
            return "I have everything I need."
        lines = []
        if form and not chat:
            lines.append(f"- Application form (2 minutes): {self.form_url(customer_id)}")
        elif form and not pending:
            lines.append("- A few questions about your application")
        lines += [f"- {r.name}" for r in pending]
        tail = "\nSend a clear photo or PDF of any document here." if pending else ""
        return "Still needed:\n" + "\n".join(lines) + tail
