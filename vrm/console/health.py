"""Live service status for the console: is each outside service actually working right now?

Each check makes the smallest real request that proves the service works, not just that a key is configured:
- AI (OpenAI Agents SDK): a tiny reply, which tells "no credits" apart from "key rejected".
- Sarvam speech (speech-to-text, text-to-speech, translation): a one-word translation, which shows the credit state.
- Sarvam calling agent: a read-only request to its call log (a call itself is proven only by placing one).
- Telegram: getMe. Email (Amazon SES): an SMTP login, nothing sent, plus the result of the last real email.
- CRM (EspoCRM): reads the signed-in API user.
Results are cached for a few minutes; the console's "Check now" refreshes them.
"""
from __future__ import annotations

import asyncio
import smtplib
import time
from datetime import datetime, timedelta, timezone

LIVE, DOWN, OFF, UNVERIFIED = "live", "down", "not_configured", "unverified"


def _row(sid: str, name: str, used_for: str, status: str, detail: str) -> dict:
    return {"id": sid, "name": name, "used_for": used_for, "status": status, "detail": detail}


def openai_reason(e: Exception) -> str:
    text, status = str(e), getattr(e, "status_code", None)
    body = getattr(e, "body", None)
    error = body.get("error", body) if isinstance(body, dict) else {}
    codes = {getattr(e, "code", None), *((error.get("type"), error.get("code")) if isinstance(error, dict) else ())}
    message = (error.get("message") if isinstance(error, dict) else "") or text
    if codes & {"insufficient_quota", "credit_balance_exhausted"} or "insufficient_quota" in text \
            or "no credits" in message.lower() or "exceeded your current quota" in message.lower():
        return "No credits: the OpenAI account has no credits left. Add credits under Billing on platform.openai.com."
    if status == 401:
        return "The API key was rejected."
    if status == 404 or "model_not_found" in text:
        return "This key cannot use the configured model."
    if status == 429:
        return "Rate limited just now; try again in a minute."
    return f"{type(e).__name__}: {text[:160]}"


class ServiceStatus:
    def __init__(self, engine, *, speech=None, voice=None, telegram=None, telegram_mode: str = "", email=None,
                 crm=None, karix_wa=None, karix_sms=None, ttl: int = 300, clock=time.time):
        self.engine, self.speech, self.voice, self.telegram = engine, speech, voice, telegram
        self.karix_wa, self.karix_sms = karix_wa, karix_sms
        self.telegram_mode, self.email, self.crm, self.ttl, self.clock = telegram_mode, email, crm, ttl, clock
        self.cache: list[dict] | None = None
        self.checked_at = 0.0

    async def results(self, refresh: bool = False) -> dict:
        if refresh or self.cache is None or self.clock() - self.checked_at > self.ttl:
            checks = {"ai": self.ai, "speech": self.speech_check, "voice": self.voice_check,
                      "telegram": self.telegram_bot, "whatsapp": self.karix_whatsapp, "sms": self.karix_sms_check,
                      "email": self.email_ses, "crm": self.espocrm}
            done = await asyncio.gather(*(asyncio.wait_for(f(), 20) for f in checks.values()), return_exceptions=True)
            self.cache = [r if isinstance(r, dict) else
                          _row(sid, sid, "", DOWN, f"The check did not finish: {type(r).__name__}")
                          for sid, r in zip(checks, done)]
            self.checked_at = self.clock()
        return {"checked_at": datetime.fromtimestamp(self.checked_at, timezone.utc).isoformat(),
                "services": self.cache}

    # ---------------------------------------------------------------- checks
    async def ai(self) -> dict:
        llm, used = self.engine.llm, "Answering customers' questions, reading documents and policy PDFs"
        if not hasattr(llm, "ping"):
            return _row("ai", "AI model", used, OFF, "No AI is set up (OPENAI_API_KEY).")
        name = f"OpenAI Agents SDK ({llm.model})"
        try:
            await llm.ping()
            return _row("ai", name, used, LIVE, "Replies work.")
        except Exception as e:
            return _row("ai", name, used, DOWN, openai_reason(e))

    async def speech_check(self) -> dict:
        """voice.speech: Sarvam or OpenAI."""
        speech = self.speech
        if speech is not None and getattr(speech, "label", "") == "OpenAI speech":
            name, used = "OpenAI speech", "Voice notes, spoken replies, voice mode and translation"
            try:
                await speech.ping()
                return _row("speech", name, used, LIVE, "Speech-to-text and text-to-speech work.")
            except Exception as e:
                return _row("speech", name, used, DOWN, openai_reason(e))
        return await self.sarvam_speech()

    async def voice_check(self) -> dict:
        """voice.calls: Sarvam or OpenAI."""
        v = self.voice
        if v is not None and getattr(v, "label", "") == "OpenAI Realtime calls":
            name, used = "OpenAI Realtime calls", "Phone calls to and from customers (over SIP)"
            if v.dialer is None:
                return _row("voice", name, used, DOWN, "Calls routed to OpenAI are answered, but outbound calls need a "
                                                       "telephony provider (TELEPHONY_PROVIDER).")
            return _row("voice", name, used, LIVE, f"Outbound calls go through {v.dialer.name}; incoming calls arrive at "
                                                   "/voice/openai/webhook. A call itself is proven only by placing one.")
        return await self.sarvam_voice()

    async def sarvam_speech(self) -> dict:
        name, used = "Sarvam speech", "Voice notes, spoken replies, voice mode and translation"
        if not self.speech:
            return _row("speech", name, used, OFF, "No speech service (voice.speech: sarvam needs SARVAM_SPEECH_API_KEY; "
                                                   "openai needs OPENAI_API_KEY).")
        try:
            r = await self.speech.http.post("https://api.sarvam.ai/translate",
                                            headers={"api-subscription-key": self.speech.api_key},
                                            json={"input": "ok", "source_language_code": "en-IN",
                                                  "target_language_code": "hi-IN", "model": "mayura:v1"})
        except Exception as e:
            return _row("speech", name, used, DOWN, f"Could not reach Sarvam: {type(e).__name__}")
        detail = {200: "Speech-to-text, text-to-speech and translation work.",
                  402: "No credits: the Sarvam speech account has run out of credits.",
                  401: "The API key was rejected.", 403: "The API key is not allowed to use this service.",
                  429: "Rate limited just now; try again in a minute."}.get(r.status_code, f"Sarvam answered HTTP {r.status_code}.")
        return _row("speech", name, used, LIVE if r.status_code == 200 else DOWN, detail)

    async def sarvam_voice(self) -> dict:
        name, used = "Sarvam calling agent", "Outbound calls to customers (Call now, calls after a CRM lead)"
        v = self.voice
        if not v:
            return _row("voice", name, used, OFF, "Not set up (SARVAM_API_KEY, org, workspace, agent and phone line).")
        now = datetime.now(timezone.utc)
        try:
            r = await v.http.get(f"{v.analytics}/attempts", headers={"X-API-Key": v.api_key},
                                 params={"start_datetime": (now - timedelta(hours=1)).isoformat(timespec="seconds"),
                                         "end_datetime": now.isoformat(timespec="seconds"), "limit": 1})
        except Exception as e:
            return _row("voice", name, used, DOWN, f"Could not reach Sarvam: {type(e).__name__}")
        if r.status_code in (401, 403):
            return _row("voice", name, used, DOWN, "The API key was rejected.")
        if r.status_code != 200:
            return _row("voice", name, used, DOWN, f"Sarvam answered HTTP {r.status_code}.")
        if not (v.connection_id and v.agent_phone_number):
            return _row("voice", name, used, DOWN, "The agent is reachable, but no phone line is set "
                                                   "(SARVAM_CONNECTION_ID, SARVAM_AGENT_PHONE).")
        return _row("voice", name, used, LIVE, f"Agent {v.app_id} is reachable; calls go out from "
                                               f"{v.agent_phone_number}. A call itself is proven only by placing one.")

    async def telegram_bot(self) -> dict:
        name, used = "Telegram bot", "Customer conversations on Telegram"
        if not self.telegram:
            return _row("telegram", name, used, OFF, "TELEGRAM_BOT_TOKEN is not set.")
        try:
            me = await self.telegram.app.bot.get_me()
        except Exception as e:
            return _row("telegram", name, used, DOWN, f"Telegram refused: {type(e).__name__}")
        return _row("telegram", name, used, LIVE, f"@{me.username}" + (f", receiving by {self.telegram_mode}"
                                                                     if self.telegram_mode else ""))

    async def karix_whatsapp(self) -> dict:
        name, used = "WhatsApp (Karix)", "Chat links and the link promised on calls"
        if not self.karix_wa:
            return _row("whatsapp", name, used, OFF, "Not set up (KARIX_WA_TOKEN, KARIX_WA_SENDER and the approved "
                                                     "link template in channels.karix_whatsapp).")
        return _row("whatsapp", name, used, UNVERIFIED,
                    f"Sends from +{self.karix_wa.sender} with template {self.karix_wa.cfg.karix_whatsapp.link_template}. "
                    "Karix has no free test call, so the first link sent proves it (see the case timeline).")

    async def karix_sms_check(self) -> dict:
        name, used = "SMS (Karix)", "Chat links when WhatsApp and Telegram are not available"
        if not self.karix_sms:
            return _row("sms", name, used, OFF, "Not set up (KARIX_SMS_KEY and KARIX_SMS_SENDER).")
        last = self.engine.store.db.execute(
            "SELECT text FROM events WHERE kind='sms' AND direction='system' ORDER BY id DESC LIMIT 1").fetchone()
        if last and last["text"].startswith("Karix refused"):
            return _row("sms", name, used, DOWN, last["text"])
        return _row("sms", name, used, UNVERIFIED if not last else LIVE,
                    f"Sender ID {self.karix_sms.sender}. " + ("The last SMS was accepted." if last else
                                                              "Nothing sent yet: the first link sent proves it."))

    async def email_ses(self) -> dict:
        name, used = "Email (Amazon SES)", "Welcome and chat-link emails, reminders"
        e = self.email
        if not e:
            return _row("email", name, used, OFF, "EMAIL_ADDRESS is not set.")

        def login() -> None:
            with smtplib.SMTP(e.smtp_host, e.smtp_port, timeout=15) as smtp:
                smtp.starttls()
                smtp.login(e.smtp_user, e.smtp_password)

        try:
            await asyncio.to_thread(login)
        except Exception as x:
            return _row("email", name, used, DOWN, f"SMTP login failed: {type(x).__name__}")
        last = self.engine.store.db.execute(
            "SELECT text FROM events WHERE kind='email' AND direction='system' ORDER BY id DESC LIMIT 1").fetchone()
        if last and last["text"].startswith("Could not email"):
            reason = last["text"].split(": ", 1)[-1]
            return _row("email", name, used, DOWN, f"Login works, but the last email was refused: {reason}")
        return _row("email", name, used, LIVE, f"Sends from {e.address}" +
                    (" (the last email went through)." if last else ". No email has been sent yet."))

    async def espocrm(self) -> dict:
        name, used = "CRM (EspoCRM)", "New leads in, case status written back"
        if not self.crm:
            return _row("crm", name, used, OFF, "ESPOCRM_URL is not set.")
        try:
            r = await self.crm.http.get(f"{self.crm.base}/App/user", headers=self.crm.headers)
        except Exception as x:
            return _row("crm", name, used, DOWN, f"Could not reach EspoCRM ({type(x).__name__}). Is WSL running?")
        return _row("crm", name, used, LIVE if r.status_code == 200 else DOWN,
                    "Reachable." if r.status_code == 200 else f"EspoCRM answered HTTP {r.status_code}.")
