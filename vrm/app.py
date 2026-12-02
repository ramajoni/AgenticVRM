"""How the Virtual RM server is put together. Read it top to bottom.

    Settings      what is switched on, read once from the environment (see .env.example)
    VirtualRM     builds every part in order:
                    1. core          configuration, AI, store, Engine, Dispatcher
                    2. channels      web chat, Telegram, WhatsApp, email, bots; message style and channel picker
                    3. links         each case's chat link, and sending it (Telegram, Karix WhatsApp / SMS, email)
                    4. integrations  CRM, case API, delivery to the receiving system, outbound calls
                    5. console       sign-in, service status
                  then mounts the routes and runs the background loops (reminders, delivery, call results, email).
    create_app()  the FastAPI app that uvicorn serves (server.py)

A channel starts only when its settings are present:
  Telegram  TELEGRAM_BOT_TOKEN                  (polling; webhook with TELEGRAM_WEBHOOK_SECRET and an https URL)
  WhatsApp  WHATSAPP_TOKEN + ...                (webhook at /whatsapp/webhook)
  Email     EMAIL_ADDRESS + ...                 (Amazon SES; IMAP for replies)
  Web chat  FORM_SECRET (+ PUBLIC_BASE_URL)     (/chat; also signs links and forms)
  Widget    WIDGET_ORIGINS                      (sites allowed to embed the chat with /widget.js)
  Karix     KARIX_WA_* / KARIX_SMS_*            (chat links by WhatsApp / SMS)
  Calls     SARVAM_* (see vrm/channels/voice.py)
  Bots      AGENT_KEYS                          (REST /agents/v1 and A2A /a2a/v1)
  CRM       ESPOCRM_*                           (/crm/espocrm/webhook)
  Case API  CASE_API_KEY                        (/cases)
  Console   CONSOLE_KEY                         (/console)
"""
from __future__ import annotations

import asyncio
import contextlib
import logging
import os
from dataclasses import dataclass, field
from pathlib import Path

from fastapi import FastAPI

from vrm.builder import api as builder_api
from vrm.channels import form_pages
from vrm.channels.a2a import A2AServer
from vrm.channels.bot_api import AgentChannel
from vrm.channels.dispatch import Dispatcher
from vrm.channels.email import EmailChannel
from vrm.channels.invites import FollowUp, link_route, LinkMailer
from vrm.channels.karix import KarixSMS, KarixWhatsApp
from vrm.channels.picker import ChannelPicker
from vrm.channels.speech import make_speech
from vrm.channels.style import ChannelStyle
from vrm.channels.openai_voice import OpenAIVoice
from vrm.channels.voice import SarvamVoice
from vrm.channels.webchat import WebChatChannel
from vrm.channels.whatsapp import WhatsAppChannel
from vrm.console import api as console_api
from vrm.console import pages as console_pages
from vrm.console.accounts import Accounts
from vrm.console.health import ServiceStatus
from vrm.core import forms, links
from vrm.core.config import load_config, parse_config
from vrm.core.engine import Engine
from vrm.core.knowledge import KnowledgeBase
from vrm.core.llm import make_llm
from vrm.core.store import Store
from vrm.integrations import api_docs, cases_api, crm, mock_destination
from vrm.integrations.delivery import DeliveryService

log = logging.getLogger("vrm.server")
STATIC = Path(__file__).resolve().parents[1] / "static"


@dataclass
class Settings:
    """What is switched on: read once from the environment."""
    config_path: str = "config/northstar_finance.yaml"
    knowledge_dir: str = "config/knowledge"
    db_path: str = "vrm.db"
    public_base_url: str = ""      # where customers reach this server (https for secure cookies and webhooks)
    form_secret: str = ""          # signs customer links, web chat sessions and forms
    console_key: str = ""
    case_api_key: str = ""
    mock_destination_key: str = ""
    telegram_token: str = ""
    telegram_webhook_secret: str = ""
    telegram_bot_username: str | None = None
    rm_ids: list[str] = field(default_factory=list)  # RM chats for alerts, e.g. ["tg:12345", "wa:9198..."]
    widget_origins: list[str] = field(default_factory=list)  # sites allowed to embed the web chat widget

    @classmethod
    def from_env(cls) -> "Settings":
        env = os.environ.get
        rm_ids = [x.strip() for x in env("RM_IDS", "").split(",") if x.strip()]
        rm_ids += [f"tg:{x.strip()}" for x in env("RM_CHAT_IDS", "").split(",") if x.strip()]  # older name
        return cls(config_path=env("VRM_CONFIG", cls.config_path), knowledge_dir=env("VRM_KNOWLEDGE", cls.knowledge_dir),
                   db_path=env("VRM_DB", cls.db_path), public_base_url=env("PUBLIC_BASE_URL", "").rstrip("/"),
                   form_secret=env("FORM_SECRET", ""), console_key=env("CONSOLE_KEY", ""),
                   case_api_key=env("CASE_API_KEY", ""), mock_destination_key=env("MOCK_DESTINATION_KEY", ""),
                   telegram_token=env("TELEGRAM_BOT_TOKEN", ""), telegram_webhook_secret=env("TELEGRAM_WEBHOOK_SECRET", ""),
                   telegram_bot_username=env("TELEGRAM_BOT_USERNAME", "").lstrip("@") or None, rm_ids=rm_ids,
                   widget_origins=[o.strip().rstrip("/") for o in env("WIDGET_ORIGINS", "").split(",") if o.strip()])

    @property
    def https(self) -> bool:
        return self.public_base_url.startswith("https://")


class VirtualRM:
    """Every part of the server, built in reading order."""

    def __init__(self, settings: Settings, *, llm=None, store: Store | None = None):
        self.settings = settings
        self._build_core(llm, store)
        self._build_channels()
        self._build_links()
        self._build_integrations()
        self._build_console()

    @classmethod
    def from_env(cls) -> "VirtualRM":
        return cls(Settings.from_env())

    # ---------------------------------------------------------------- 1. core
    def _build_core(self, llm, store) -> None:
        s = self.settings
        self.cfg = load_config(s.config_path)
        self.knowledge = KnowledgeBase(s.knowledge_dir)
        llm = llm or make_llm(self.cfg.client.name, self.cfg.client.rm_name, self.knowledge)
        store = store or Store(s.db_path)
        form_url = None
        if s.public_base_url and s.form_secret:
            form_url = lambda cid: f"{s.public_base_url}/forms/{forms.make_token(s.form_secret, cid)}"  # noqa: E731
        elif s.public_base_url:
            log.warning("PUBLIC_BASE_URL is set but FORM_SECRET is not: application forms are disabled")
        self.engine = Engine(self.cfg, store, llm, form_url=form_url)
        published = store.setting("active_config_version")  # a configuration approved in the console wins
        if published and (content := store.config_content(published)):
            self.engine.activate(parse_config(content))
            self.cfg = self.engine.cfg
            log.info("using the published configuration %s (approved in the console), not %s", self.cfg.version,
                     s.config_path)
        self.dispatcher = Dispatcher(s.rm_ids, route=self.engine.reach)  # reminders go where the customer last wrote

    # ---------------------------------------------------------------- 2. channels
    def _build_channels(self) -> None:
        s, engine, dispatcher = self.settings, self.engine, self.dispatcher
        self.speech = make_speech(self.cfg.voice)  # voice.speech: Sarvam or OpenAI, for voice notes and spoken replies
        self.whatsapp = WhatsAppChannel.from_env(engine, dispatcher, self.cfg.channels.whatsapp)
        self.email = EmailChannel.from_env(engine, dispatcher, self.cfg.channels.email)
        self.telegram = None
        if s.telegram_token:
            from vrm.channels.telegram import TelegramChannel
            self.telegram = TelegramChannel(engine, dispatcher, s.telegram_token, link_secret=s.form_secret,
                                            webhook_secret=s.telegram_webhook_secret, speech=self.speech)
        self.webchat = WebChatChannel(engine, dispatcher, s.form_secret, secure_cookie=s.https,
                                      speech=self.speech,
                                      widget_origins=s.widget_origins) if s.form_secret else None
        self.bots = AgentChannel.from_env(engine, dispatcher, s.form_secret)  # bot to bot (AGENT_KEYS)
        for channel in (self.whatsapp, self.email, self.telegram, self.webchat, self.bots):
            if channel:
                dispatcher.register(channel)
        self.style = ChannelStyle(engine, engine.llm)  # the same content, shaped (and with AI, rephrased) per channel
        dispatcher.style = self.style.render
        dispatcher.picker = ChannelPicker(engine, dispatcher, engine.llm)  # where reminders and RM messages go
        if self.webchat:
            self.webchat.style = self.style.render  # spoken replies and voice mode use the voice form

    # ---------------------------------------------------------------- 3. links: each case's chat link, and sending it
    def _build_links(self) -> None:
        self.mailer = LinkMailer(self.engine, self.email, self.linker) if self.email and self.webchat else None
        self.karix_wa, self.karix_sms = KarixWhatsApp.from_env(self.cfg.channels), KarixSMS.from_env(self.cfg.channels)
        self.link_channels = {name for name, ch in (("whatsapp", self.karix_wa), ("sms", self.karix_sms)) if ch}
        # Reminders and RM messages for web chat customers, and for links not opened yet, reach the customer's phone
        # (WhatsApp, else SMS) and inbox too: a web page cannot notify anyone.
        self.follow_up = FollowUp(self.engine, self.linker, self.mailer, self.karix_wa, self.karix_sms) \
            if self.webchat else None
        if self.follow_up:
            self.webchat.relay = self.follow_up.relay
            self.dispatcher.unopened = self.follow_up.relay

    def linker(self, case) -> dict:
        """The case's signed links (web chat and Telegram): the same every time, so one loan has one link."""
        s = self.settings
        token = links.case_token(s.form_secret, case)
        tg = links.telegram_link(s.telegram_bot_username, token) if s.telegram_bot_username else None
        web = f"{s.public_base_url}/chat?t={token}" if s.public_base_url and self.webchat else None
        prefer_web = self.engine.config_for(case).crm.channel_preference[:1] == ["wc"]
        return {"telegram": tg, "web": web, "token": token, "primary": (web or tg) if prefer_web else (tg or web)}

    async def announce(self, case, link: dict | None = None) -> dict:
        """A new case (or the link the calling agent promised): the chat link goes to the customer's phone on the
        best channel that works - Telegram if they shared this number with the bot, else WhatsApp, else SMS - and
        by email."""
        engine, out, link = self.engine, {}, link or self.linker(case)
        available = set(self.dispatcher.channels) | self.link_channels
        for channel in [c for c in link_route(engine, case, available) if c != "email"]:
            try:
                if channel == "telegram" and self.telegram:
                    out[channel] = await self.telegram.welcome_new_case(case, link.get("web"))
                elif channel == "whatsapp" and self.karix_wa and link.get("web"):
                    out[channel] = await self.karix_wa.send_link(engine, case, case.whatsapp or engine.phone_of(case),
                                                                 link["web"])
                elif channel == "sms" and self.karix_sms and link.get("web"):
                    out[channel] = await self.karix_sms.send_link(engine, case, engine.phone_of(case), link["web"])
                else:
                    continue
            except Exception:
                log.exception("%s link failed for %s", channel, case.urid)
                out[channel] = {"sent": False, "detail": f"{channel} did not accept the message; see the server log."}
            if channel != "telegram":  # Telegram logs its own welcome
                engine.store.log(engine.store.get_case_by_urid(case.urid).customer_id, "system", channel,
                                 out[channel]["detail"], engine.clock())
            if out[channel].get("sent"):
                break  # one phone message is enough; the email below is the written record
        case = engine.store.get_case_by_urid(case.urid)  # Telegram may have started it on a chat
        if self.mailer and case.email and engine.config_for(case).crm.email_link:
            ok = await self.mailer.invite(case)
            last = [r["text"] for r in engine.store.timeline(case.customer_id) if r["kind"] == "email"][-1:]
            out["email"] = {"sent": ok, "detail": last[0] if last else ""}
        return out

    # ---------------------------------------------------------------- 4. integrations
    def _build_integrations(self) -> None:
        s, engine, dispatcher = self.settings, self.engine, self.dispatcher
        self.crm_client = crm.EspoCRMClient.from_env()
        self.crm_sync = crm.CrmStatusSync(engine, self.crm_client) if self.crm_client else None  # lead status
        self.delivery = DeliveryService(engine, dispatcher, self.cfg.destination,
                                        on_change=self.crm_delivery_status) if self.cfg.destination else None
        calls = OpenAIVoice if self.cfg.voice.calls == "openai" else SarvamVoice  # voice.calls in the config
        self.voice = calls.from_env(engine, dispatcher, self.cfg.voice)
        if self.voice and s.form_secret:
            self.voice.follow_up = self.announce  # after a call: the link the agent promised goes out
            self.voice.link_channels = self.link_channels  # so the agent is told WhatsApp / SMS when Karix is set up
        with_links = bool(s.form_secret)
        self.espocrm = crm.espocrm_from_env(engine, dispatcher, self.voice, self.linker if with_links else None,
                                            self.crm_client, self.mailer, self.announce if with_links else None)

    async def crm_case_created(self, case, link: dict) -> None:
        if self.crm_sync and case.crm_id:
            await self.crm_sync.write(case, "created", urid=case.urid, link=links.primary(link))
        await self.announce(case, link)

    async def crm_delivery_status(self, case, status: str, ack_id: str | None) -> None:
        if self.crm_sync and case.crm_id:  # at once; the status sync would also catch it on its next run
            await self.crm_sync.write(case, status, ack=ack_id or "")

    # ---------------------------------------------------------------- 5. console
    def _build_console(self) -> None:
        s = self.settings
        self.accounts = Accounts(self.engine.store, s.form_secret or s.console_key, s.console_key,
                                 secure_cookie=s.https) if s.console_key else None  # the key sets up the first admin
        self.service_status = ServiceStatus(
            self.engine, speech=self.speech, voice=self.voice, telegram=self.telegram,
            karix_wa=self.karix_wa, karix_sms=self.karix_sms, email=self.email, crm=self.crm_client,
            telegram_mode="webhook" if s.telegram_webhook_secret and s.https else "polling")

    # ---------------------------------------------------------------- routes
    def mount(self, app: FastAPI) -> None:
        s, engine, dispatcher = self.settings, self.engine, self.dispatcher
        inbound = {"tags": ["Inbound webhooks"]}
        api_docs.document_outbound(app)  # the receiving-system contract, listed under Webhooks in /docs
        # channels
        if self.whatsapp:
            app.include_router(self.whatsapp.router, **inbound)
        if self.webchat:
            app.include_router(self.webchat.router, include_in_schema=False)  # the chat page's own API
        if self.telegram and s.telegram_webhook_secret:
            app.include_router(self.telegram.router, **inbound)
        if self.bots:
            app.include_router(self.bots.router)  # bots speaking for customers (REST)
            app.include_router(A2AServer(self.bots, base_url=s.public_base_url, version=api_docs.VERSION).router)
        app.include_router(form_pages.make_router(engine, dispatcher, s.form_secret, STATIC), include_in_schema=False)
        # integrations
        if self.voice:
            app.include_router(self.voice.router, **inbound)
        if self.espocrm:
            app.include_router(self.espocrm, **inbound)
        if s.case_api_key and s.form_secret:
            app.include_router(cases_api.make_router(engine, s.case_api_key, linker=self.linker, delivery=self.delivery,
                                                     on_created=self.crm_case_created, mailer=self.mailer))
        if s.mock_destination_key:  # PoC only: a stand-in receiving system
            app.include_router(mock_destination.make_router(engine.store.db, s.mock_destination_key),
                               tags=["Mock receiving system (PoC)"])
        # console
        if self.accounts:
            app.include_router(self.accounts.router, include_in_schema=False)
        with_links = bool(s.form_secret)
        app.include_router(builder_api.make_router(engine, s.console_key, accounts=self.accounts,
                                                   agents_dir=Path("config/agents"),
                                                   upload_dir=Path("config/policies/uploads"),
                                                   published_dir=Path("config/published")), include_in_schema=False)
        app.include_router(console_api.make_router(engine, dispatcher, self.knowledge, s.console_key, self.voice,
                                                   self.delivery, self.linker if with_links else None, self.mailer,
                                                   self.accounts, self.announce if with_links else None,
                                                   self.service_status, follow_up=self.follow_up),
                           include_in_schema=False)
        app.include_router(console_pages.make_router(s.console_key, STATIC / "console"), include_in_schema=False)

        @app.get("/health", tags=["Health"], summary="Liveness and what is switched on")
        async def health() -> dict:
            return {"ok": True, "channels": sorted(dispatcher.channels), "forms": bool(engine.form_url),
                    "config_version": engine.cfg.version, "delivery": bool(self.delivery)}

    # ---------------------------------------------------------------- background loops
    async def _every(self, seconds, job, what: str) -> None:
        while True:
            await asyncio.sleep(seconds() if callable(seconds) else seconds)
            try:
                await job()
            except Exception:
                log.exception("%s failed", what)

    async def _send_reminders(self) -> None:
        await self.dispatcher.deliver(await self.engine.due_nudges())

    @contextlib.asynccontextmanager
    async def lifespan(self, _: FastAPI):
        tasks = [asyncio.create_task(self._every(lambda: self.engine.cfg.nudge.check_every_seconds,
                                                 self._send_reminders, "reminder run"))]
        if self.delivery:
            tasks.append(asyncio.create_task(self._every(10, self.delivery.run_due, "delivery run")))
        if self.crm_sync:  # the CRM record follows the case: opened, documents, RM review, delivered
            tasks.append(asyncio.create_task(self._every(15, self.crm_sync.run, "CRM status sync")))
        if self.voice:  # call results from Sarvam for any call whose webhook has not arrived
            tasks.append(asyncio.create_task(self._every(60, self.voice.reconcile, "call result check")))
        if self.email:
            tasks.append(asyncio.create_task(self.email.poll_forever()))
        telegram_mode = await self._start_telegram()
        self._log_startup(telegram_mode)
        yield
        for task in tasks:
            task.cancel()
        if self.telegram:
            await self.telegram.stop()

    async def _start_telegram(self) -> str:
        s = self.settings
        if not self.telegram:
            return "off"
        if not s.telegram_webhook_secret:
            await self.telegram.start_polling()
            return "polling"
        if s.https:
            await self.telegram.start_webhook(s.public_base_url)
            return "webhook"
        await self.telegram.app.initialize()
        await self.telegram.app.start()
        return "webhook (set it with setWebhook: PUBLIC_BASE_URL is not https)"

    def _log_startup(self, telegram_mode: str) -> None:
        s, cfg, email = self.settings, self.engine.cfg, self.email
        ai = f"{type(self.engine.llm).__name__} {getattr(self.engine.llm, 'model', '')}".strip()
        email_state = ("off (set EMAIL_ADDRESS)" if not email else
                       f"{email.address} via {email.smtp_host}{'' if email.reads_replies else ', send-only'}"
                       f"{', chat links' if self.mailer and cfg.crm.email_link else ''}")
        log.info("config %s | AI: %s | channels: %s | Telegram: %s | forms: %s | CRM webhook: %s | case API: %s | "
                 "delivery: %s | voice calls: %s | speech: %s | email: %s | RMs: %s", cfg.version, ai,
                 sorted(self.dispatcher.channels), telegram_mode, "on" if self.engine.form_url else "off",
                 crm.WEBHOOK_PATH if self.espocrm else "off", "on" if s.case_api_key else "off",
                 cfg.destination.name if self.delivery else "off", self.voice.label if self.voice else "off",
                 self.speech.label if self.speech else "off", email_state,
                 self.dispatcher.rm_ids)


def create_app(rm: VirtualRM | None = None) -> FastAPI:
    """The FastAPI app: the integration API is documented at /docs (console and chat endpoints are internal)."""
    rm = rm or VirtualRM.from_env()
    app = FastAPI(title="Ajoni Virtual RM API", version=api_docs.VERSION, description=api_docs.DESCRIPTION,
                  openapi_tags=api_docs.TAGS, lifespan=rm.lifespan)
    rm.mount(app)
    app.state.rm = rm
    return app
