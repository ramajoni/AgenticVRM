"""Starting a case and opening it: from the CRM or a link, binding the customer's link to a chat, consent,
opt-out, and one application on many channels (the same case, history and documents everywhere).
"""
from __future__ import annotations

import logging
from datetime import datetime

from vrm.core.engine.base import CHANNEL_NAMES, Outbound
from vrm.core.store import Case

log = logging.getLogger(__name__)


class CasesMixin:
    """Starting cases, binding links, consent, opt-out, and one case on many channels."""

    async def on_start(self, customer_id: str, display_name: str | None) -> list[Outbound]:
        now = self.clock()
        channel = customer_id.split(":", 1)[0] if ":" in customer_id else "direct"
        case = self.store.create_case(customer_id, channel, display_name, now, config_version=self.cfg.version)
        first = display_name.split()[0] if display_name and display_name.split() else None
        if self.cfg.client.welcome:
            greeting = f"{self.welcome(case, first)} Which product did you apply for?"
        else:
            greeting = (f"Hi{' ' + display_name if display_name else ''}, I'm the Virtual RM at "
                        f"{self.cfg.client.name}, working with {self.cfg.client.rm_name}. "
                        "I'll help you get your documents in. Which product did you apply for?")
        options = [(p.name, pid) for pid, p in self.cfg.products.items()]
        return self._say(customer_id, greeting, now, options=options)

    async def start_outreach(self, customer_id: str, full_name: str | None, product_id: str | None = None,
                             *, crm_id: str | None = None) -> list[Outbound]:
        """A customer was added in the CRM: open a case and send the first message ourselves."""
        if not self.open_crm_case(customer_id, full_name, product_id, crm_id=crm_id):
            return []
        return self.outreach(customer_id)

    def open_crm_case(self, customer_id: str, full_name: str | None, product_id: str | None = None,
                      *, crm_id: str | None = None, profile: dict | None = None) -> bool:
        """Open a case for a customer added in the CRM. False if they already have one."""
        now = self.clock()
        if self.store.get_case(customer_id):
            # Never restart an open case: create_case would wipe its documents.
            self.store.log(customer_id, "system", "crm", f"CRM record {crm_id} received; case already open", now)
            return False
        channel = customer_id.split(":", 1)[0]
        self.store.create_case(customer_id, channel, full_name, now, origin="crm", crm_id=crm_id,
                               config_version=self.cfg.version, profile=self._clean_profile(product_id, profile))
        if product_id in self.cfg.products:
            self.store.update_case(customer_id, product_id=product_id, state="ask_name")
        self.store.log(customer_id, "system", "crm", f"Added in CRM (record {crm_id})", now)
        return True

    def create_linked_case(self, crm_ref: str | None, product_id: str | None, display_name: str | None,
                           profile: dict | None = None, phone: str | None = None,
                           application_no: str | None = None, email: str | None = None) -> Case:
        """A case that waits for the customer: they bind it to a chat by opening a signed link.

        Its address stays "urid:<URID>" until then, so nothing can be sent to it by mistake.
        """
        now = self.clock()
        urid = self.store.new_urid(now)
        cid = f"urid:{urid}"
        self.store.create_case(cid, "pending", display_name, now, origin="crm", crm_id=crm_ref, urid=urid,
                               config_version=self.cfg.version, profile=self._clean_profile(product_id, profile),
                               phone=phone, application_no=application_no, email=email)
        if product_id in self.cfg.products:
            self.store.update_case(cid, product_id=product_id, state="ask_name")
        ref = f" (CRM reference {crm_ref})" if crm_ref else ""
        self.store.log(cid, "system", "crm", f"Case {urid} created{ref}; waiting for the customer to open their link", now)
        return self.store.get_case(cid)

    def _clean_profile(self, product_id: str | None, profile: dict | None) -> dict:
        """Keep only known applicant facts with allowed values (a CRM may send the label); the rest is asked in chat."""
        product = self.cfg.products.get(product_id) if product_id else None
        if not product or not profile:
            return {}
        clean = {}
        for f in product.applicant_fields:
            given = str(profile.get(f.id) or "").strip().lower()
            value = next((v for v, label in f.options.items() if given in (v.lower(), label.lower())), None)
            if given and value:
                clean[f.id] = value
        return clean

    def bind(self, urid: str, customer_id: str, display_name: str | None) -> list[Outbound]:
        """The customer opened their case link on a channel: attach the case to that chat.

        One application keeps one context: the first channel becomes the case's address, and opening the same
        link on another channel (or chat) links that one to the same case, with its history and documents.
        """
        now = self.clock()
        case = self.store.get_case_by_urid(urid)
        if case and case.bound and self.store.case_id(customer_id) == case.customer_id:
            self._arrived(customer_id)
            return self._via(customer_id, self._resume(case, now))  # this chat already has the application
        if not case or case.stage in ("closed", "delivered"):
            return [Outbound("customer", "This link is no longer valid. Please ask your relationship manager for "
                                         "a new one.", customer_id)]
        existing = self.store.get_case(customer_id)
        if existing:
            if existing.stage not in ("closed", "delivered", "complete"):
                return [Outbound("customer", f"You already have an application in progress here (ref {existing.urid}). "
                                             "Please finish it first, or ask your relationship manager for help.",
                                 customer_id)]
            if existing.customer_id == customer_id:
                self.store.rekey(customer_id, f"{customer_id}~{existing.urid}", existing.channel)  # archive the old one
            else:
                self.store.unlink_address(customer_id)  # this chat was linked to a finished application
        if case.bound:
            return self._link_channel(case, customer_id, now)
        channel = customer_id.split(":", 1)[0]
        self.store.rekey(case.customer_id, customer_id, channel)
        name = case.display_name or display_name
        self.store.update_case(customer_id, display_name=name, last_customer_at=now, last_address=customer_id)
        self.store.log(customer_id, "system", "bind", f"Customer opened their link on {CHANNEL_NAMES.get(channel, channel)}", now)
        case = self.store.get_case(customer_id)
        cfg = self.config_for(case)
        first = name.split()[0] if name and name.split() else ""
        hello = self.welcome(case, first)
        if cfg.consent.required:
            self.store.update_case(customer_id, state="consent")
            consent = cfg.consent.text.format(client=cfg.client.name)
            return self._say(customer_id, hello, now) + self._say(
                customer_id, f"Before we start: {consent} Do you agree?", now,
                options=[("I agree", "consent:yes"), ("No, thanks", "consent:no")])
        return self._say(customer_id, hello, now) + self._resume(case, now, log=False)

    def _consent(self, case: Case, agreed: bool, now: datetime) -> list[Outbound]:
        cfg = self.config_for(case)
        cid = case.customer_id
        if not agreed:
            self.store.update_case(cid, opted_out_at=now)
            self.store.log(cid, "system", "consent", "Customer declined consent; nothing will be collected", now)
            out = self._say(cid, f"Understood. We won't collect anything. {cfg.client.rm_name_cap} may contact you to "
                                 "discuss other options. If you change your mind, reply START.", now)
            return out + self._escalate(cid, "Customer declined consent when opening their link.", now)
        self.store.update_case(cid, consent_at=now, opted_out_at=None,
                               state="ask_name" if case.product_id else "choose_product")
        self.store.log(cid, "system", "consent",
                       f"Consent given (version {cfg.consent.version}): {cfg.consent.text.format(client=cfg.client.name)}", now)
        return self._resume(self.store.get_case(cid), now, log=False)

    def _resume(self, case: Case, now: datetime, *, log: bool = True) -> list[Outbound]:
        """Repeat the question the case is waiting on."""
        cid, cfg = case.customer_id, self.config_for(case)
        if log:
            self.store.log(cid, "system", "bind", "Customer reopened their link", now)
        if case.state == "consent":
            return self._say(cid, "Before we start, please confirm you agree so I can help with your application.",
                             now, options=[("I agree", "consent:yes"), ("No, thanks", "consent:no")])
        if case.state == "choose_product":
            return self._say(cid, "Which product did you apply for?", now,
                             options=[(p.name, pid) for pid, p in cfg.products.items()])
        if case.state == "ask_name":
            return self._say(cid, "To begin, please reply with your full name exactly as on your PAN card.", now)
        if case.state == "ask_profile":
            return self._ask_profile(case, now)
        if case.state == "form":
            return self._ask_form(case, now)
        return self._say(cid, self._checklist_text(cid), now)

    def opt_out(self, customer_id: str, now: datetime) -> list[Outbound]:
        self.store.update_case(customer_id, opted_out_at=now)
        self.store.log(customer_id, "system", "optout", "Customer opted out: no reminders or calls", now)
        return self._say(customer_id, "Done - you won't get any more reminders from us. Reply START whenever you "
                                      "want to continue your application.", now)

    def opt_in(self, case: Case, now: datetime) -> list[Outbound]:
        self.store.update_case(case.customer_id, opted_out_at=None, nudge_count=0, last_customer_at=now)
        self.store.log(case.customer_id, "system", "optout", "Customer opted back in", now)
        if case.state == "consent":  # declined consent earlier: ask again
            return self._resume(case, now, log=False)
        return self._say(case.customer_id, "Welcome back.", now) + self._resume(case, now, log=False)

    def _arrived(self, address: str) -> None:
        """The customer wrote from this address: later messages for the case go back there."""
        case = self.store.get_case(address)
        if case and case.last_address != address:
            self.store.update_case(address, last_address=address)

    def _via(self, address: str, out: list[Outbound]) -> list[Outbound]:
        """Replies go to the channel the customer used, even when the case started on another one."""
        cid = self.store.case_id(address)
        if cid != address:
            for m in out:
                if m.to == "customer" and m.customer_id == cid:
                    m.customer_id = address
        return out

    def reach(self, customer_id: str) -> str:
        """Where a message for a case goes (Dispatcher.route): the address the customer last wrote from."""
        case = self.store.get_case(customer_id)
        if not case or customer_id != case.customer_id or not case.last_address:
            return customer_id  # an explicit address, or nothing better known
        return case.last_address if self.store.case_id(case.last_address) == case.customer_id else customer_id

    def channels_of(self, case: Case) -> list[str]:
        """The channels this application has been used on, e.g. ["wc", "tg"]."""
        seen = []
        for a in self.store.addresses(case.customer_id) if case.bound else []:
            if a.split(":", 1)[0] not in seen:
                seen.append(a.split(":", 1)[0])
        return seen

    def resume(self, address: str) -> list[Outbound]:
        """Repeat where the application stands (e.g. /start on a chat already linked to an application)."""
        case = self.store.get_case(address)
        if not case:
            return []
        self._arrived(address)
        return self._via(address, self._resume(case, self.clock(), log=False))

    def _link_channel(self, case: Case, address: str, now: datetime) -> list[Outbound]:
        """The customer opened their application's link on another channel: same case, same context."""
        channel = address.split(":", 1)[0]
        self.store.link_address(address, case.customer_id, now)
        self.store.update_case(case.customer_id, last_address=address)
        self.store.log(case.customer_id, "system", "bind",
                       f"Customer also connected on {CHANNEL_NAMES.get(channel, channel)}", now)
        name = (case.full_name or case.display_name or "").split()
        loan = f", loan {case.application_no}" if case.application_no else ""
        hello = (f"Welcome back{', ' + name[0] if name else ''}. This is the same application (ref {case.urid}{loan}): "
                 "everything you shared before is saved, and you can carry on here.")
        return self._via(address, self._say(case.customer_id, hello, now) + self._resume(case, now, log=False))
