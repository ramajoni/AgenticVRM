"""Telegram channel adapter for the Virtual RM engine.

Customers chat with the bot (customer id "tg:<chat id>"). A case created by the CRM is bound to a chat
when the customer opens its signed link (t.me/<bot>?start=<token>); the bot cannot message anyone first.
RMs listed in RM_IDS as "tg:<chat id>" receive escalations and can run /briefing and /case <customer id>.

Two modes: a webhook at /webhooks/telegram (set TELEGRAM_WEBHOOK_SECRET; Telegram sends it back in the
X-Telegram-Bot-Api-Secret-Token header, and repeated update ids are ignored), or polling when it is not set.
"""
from __future__ import annotations

import hmac
import html
import logging
import mimetypes
import re

from fastapi import APIRouter, HTTPException, Request
from telegram import (BotCommand, InlineKeyboardButton, InlineKeyboardMarkup, KeyboardButton, ReplyKeyboardMarkup,
                      ReplyKeyboardRemove, Update)
from telegram.ext import (Application, CallbackQueryHandler, CommandHandler, ContextTypes, MessageHandler,
                          filters)

from vrm.channels.dispatch import Dispatcher
from vrm.core import links
from vrm.core.engine import Engine, Outbound

log = logging.getLogger(__name__)
SUPPORTED_MEDIA = {"application/pdf", "image/jpeg", "image/png", "image/webp", "image/gif"}
SHARE_BUTTON = "📱 Share my phone number"
FINISHED = ("closed", "delivered", "complete")
WEBHOOK_PATH = "/webhooks/telegram"


class TelegramChannel:
    prefix = "tg"

    def __init__(self, engine: Engine, dispatcher: Dispatcher, token: str, *, link_secret: str = "",
                 webhook_secret: str = "", app: Application | None = None, speech=None):
        self.engine, self.dispatcher, self.speech = engine, dispatcher, speech  # speech: SarvamSpeech or None
        self.link_secret, self.webhook_secret = link_secret, webhook_secret
        if app is None:
            builder = Application.builder().token(token)
            if webhook_secret:
                builder = builder.updater(None)  # updates arrive through the webhook endpoint instead
            app = builder.build()
        self.app = app
        self.app.add_handler(CommandHandler("start", self.start))
        self.app.add_handler(CommandHandler("stop", self.stop_command))
        self.app.add_handler(CommandHandler("status", self.status))
        self.app.add_handler(CommandHandler("help", self.help_command))
        self.app.add_handler(CommandHandler("briefing", self.briefing))
        self.app.add_handler(CommandHandler("case", self.case))
        self.app.add_handler(CommandHandler("myid", self.myid))
        self.app.add_handler(CallbackQueryHandler(self.choice))
        self.app.add_handler(MessageHandler(filters.PHOTO | filters.Document.ALL, self.file))
        self.app.add_handler(MessageHandler(filters.VOICE | filters.AUDIO, self.voice))
        self.app.add_handler(MessageHandler(filters.CONTACT, self.contact))
        self.app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, self.text))
        self.router = APIRouter()
        self.router.add_api_route(WEBHOOK_PATH, self.webhook, methods=["POST"], summary="Telegram updates (webhook mode)")

    async def start_polling(self) -> None:
        await self.app.initialize()
        await self.app.start()
        await self._menu()
        await self.app.updater.start_polling(allowed_updates=Update.ALL_TYPES)

    async def _menu(self) -> None:
        """The commands Telegram shows in the bot's menu button."""
        try:
            await self.app.bot.set_my_commands([BotCommand("start", "Find or continue your application"),
                                                BotCommand("status", "Your progress and documents"),
                                                BotCommand("help", "How this works"),
                                                BotCommand("stop", "Stop reminders")])
        except Exception:
            log.warning("could not set the Telegram command menu", exc_info=True)

    async def start_webhook(self, public_base_url: str) -> None:
        await self.app.initialize()
        await self.app.start()
        await self.app.bot.set_webhook(public_base_url.rstrip("/") + WEBHOOK_PATH, secret_token=self.webhook_secret,
                                       allowed_updates=Update.ALL_TYPES)
        await self._menu()

    async def stop(self) -> None:
        if self.app.updater and self.app.updater.running:
            await self.app.updater.stop()
        await self.app.stop()
        await self.app.shutdown()

    async def webhook(self, request: Request) -> dict:
        """Telegram's webhook: verified by the secret header; each update id is processed once."""
        given = request.headers.get("x-telegram-bot-api-secret-token", "")
        if not self.webhook_secret or not hmac.compare_digest(given, self.webhook_secret):
            raise HTTPException(401, "invalid secret token")
        data = await request.json()
        update_id = data.get("update_id")
        if update_id is None:
            raise HTTPException(400, "not a Telegram update")
        if not self.engine.store.first_time(f"tg-update:{update_id}", self.engine.clock()):
            return {"ok": True, "duplicate": True}
        await self.app.process_update(Update.de_json(data, self.app.bot))
        return {"ok": True}

    @staticmethod
    def _cid(update: Update) -> str:
        return f"tg:{update.effective_chat.id}"

    def _is_rm(self, update: Update) -> bool:
        return self.dispatcher.is_rm(self._cid(update))

    # ---- handlers -----------------------------------------------------------
    async def start(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        user = update.effective_user
        cid = self._cid(update)
        if ctx.args:  # opened from a case link: t.me/<bot>?start=<token>
            await self.dispatcher.deliver(self.bind(ctx.args[0], cid, user.first_name if user else None))
            return
        case = self.engine.store.get_case(cid)
        linked_mode = self.engine.cfg.crm.channel_preference[:1] in (["tg"], ["wc"])  # applications come from the CRM
        share = ReplyKeyboardMarkup([[KeyboardButton(SHARE_BUTTON, request_contact=True)]], resize_keyboard=True,
                                    one_time_keyboard=True)
        if case and case.origin == "crm" and case.stage not in ("closed", "delivered"):
            await self.dispatcher.deliver(self.engine.resume(cid))  # a loan application carries on; never restarted
            if linked_mode and not self.engine.store.telegram_phone_for(cid):
                await update.message.reply_text(f"Tip: tap “{SHARE_BUTTON}” so I can message you here about "
                                                "future applications.", reply_markup=share)
            return
        if linked_mode:  # find this customer's application by the phone number they share with the bot
            await update.message.reply_text(self.ask_number_text(), reply_markup=share)
            return
        await self.dispatcher.deliver(await self.engine.on_start(cid, user.first_name))

    def ask_number_text(self) -> str:
        return (f"Welcome to the {self.engine.cfg.client.name} Virtual RM. To find your loan application, tap "
                f"\u201c{SHARE_BUTTON}\u201d below. Your number is used only to match your application, and I will "
                "message you here when a new one is opened for you.")

    async def contact(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        """The customer shared a phone number with the button: link it to this chat and find their application."""
        msg, user = update.message, update.effective_user
        ack, out = self.handle_contact(self._cid(update), user.id if user else None, msg.contact.user_id,
                                       msg.contact.phone_number, user.first_name if user else None)
        await msg.reply_text(ack, reply_markup=ReplyKeyboardRemove())
        await self.dispatcher.deliver(out)

    def handle_contact(self, cid: str, sender_id, contact_user_id, phone_raw: str,
                       first_name: str | None) -> tuple[str, list[Outbound]]:
        from vrm.integrations.crm import normalize_phone
        if not contact_user_id or contact_user_id != sender_id:  # someone else's contact card: not proof of anything
            return "Please use the button below the chat to share your own number.", []
        phone = normalize_phone(phone_raw, self.engine.cfg.crm.default_country_code)
        if not phone:
            return "Sorry, I could not read that number.", []
        now = self.engine.clock()
        self.engine.store.save_telegram_contact(phone, cid, first_name, now)
        mine = self.engine.store.get_case(cid)
        if mine and mine.stage not in FINISHED:
            self.engine.store.log(mine.customer_id, "system", "telegram", "Customer shared their phone number on Telegram", now)
            return "Thanks, your number is saved.", self.engine.resume(cid)
        found = next((c for c in self.engine.store.open_cases_for_phone(phone) if c.customer_id != cid), None)
        if not found:
            return ("Thanks, your number is saved. I could not find an open application for it yet; I will message you "
                    "here as soon as one is opened for you."), []
        self.engine.store.log(found.customer_id, "system", "telegram",
                              "Customer shared their phone number on Telegram; their application was found by it", now)
        return "Thanks, I found your application.", self.engine.bind(found.urid, cid, first_name)

    async def welcome_new_case(self, case, web_link: str | None = None) -> dict:
        """A new case: if the customer has shared this phone number with the bot, start it on Telegram right away."""
        phone = self.engine.phone_of(case)
        cid = self.engine.store.telegram_address_for(phone) if phone else None
        if not cid:
            return {"sent": False, "detail": "Not on Telegram yet: the customer has not shared this number with the bot "
                                             "(they can open the bot and tap Share my phone number)."}
        now = self.engine.clock()
        busy = self.engine.store.get_case(cid)
        if busy and busy.customer_id != case.customer_id and busy.stage not in FINISHED:
            # One chat holds one application: tell them about this one and where to continue it.
            ref = case.application_no or case.urid
            first = (case.display_name or "").split()
            text = (f"Hello{' ' + first[0] if first else ''}, {self.engine.config_for(case).client.name} has opened a new "
                    f"loan application for you ({ref}). " + (f"You can continue it here: {web_link}" if web_link else
                                                            "Your relationship manager will send you the link."))
            await self.dispatcher.channels[self.prefix].send(cid.split(":", 1)[1], Outbound("customer", text, cid),
                                                              to_rm=False)
            self.engine.store.log(case.customer_id, "system", "telegram", "Told the customer on Telegram; that chat "
                                  "already has another open application, so this one continues from the link", now)
            return {"sent": True, "detail": "Sent on Telegram with the chat link (that chat already has another open "
                                            "application)."}
        out = self.engine.bind(case.urid, cid, None)
        await self.dispatcher.deliver(out)
        self.engine.store.log(cid, "system", "telegram", "Welcome sent on Telegram automatically: the customer had "
                              "shared this phone number with the bot", now)
        return {"sent": True, "detail": "Welcome sent on Telegram."}

    def bind(self, token: str, cid: str, first_name: str | None) -> list[Outbound]:
        urid = links.read_bind_token(self.link_secret, token) if self.link_secret else None
        if not urid:
            return [Outbound("customer", "This link is invalid or has expired. Please ask your relationship manager "
                                         "for a new one.", cid)]
        return self.engine.bind(urid, cid, first_name)

    async def stop_command(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        cid = self._cid(update)
        if self.engine.store.get_case(cid):
            await self.dispatcher.deliver(self.engine.opt_out(cid, self.engine.clock()))

    async def choice(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        q = update.callback_query
        await q.answer()
        await q.edit_message_reply_markup(None)
        await self.dispatcher.deliver(await self.engine.on_choice(self._cid(update), q.data))

    async def text(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        await ctx.bot.send_chat_action(update.effective_chat.id, "typing")
        await self.dispatcher.deliver(await self.engine.on_text(self._cid(update), update.message.text))

    async def file(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        msg = update.message
        if msg.photo:
            tg_file, media_type, name = await msg.photo[-1].get_file(), "image/jpeg", "photo.jpg"
        else:
            doc = msg.document
            media_type = doc.mime_type or mimetypes.guess_type(doc.file_name or "")[0] or ""
            name = doc.file_name or ""
            if media_type not in SUPPORTED_MEDIA:
                await msg.reply_text("Please send a photo or a PDF of the document.")
                return
            tg_file = await doc.get_file()
        await ctx.bot.send_chat_action(update.effective_chat.id, "typing")
        await msg.reply_text("Got it, checking your document...")
        data = bytes(await tg_file.download_as_bytearray())
        await self.dispatcher.deliver(await self.engine.on_file(self._cid(update), data, media_type, name))

    async def voice(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        """A voice note: transcribed by Sarvam (Telegram sends OGG/Opus, which Sarvam accepts), then handled as text."""
        msg = update.message
        if self.speech is None:
            await msg.reply_text("Please type your message - voice notes are not switched on yet.")
            return
        media = msg.voice or msg.audio
        if media.file_size and media.file_size > 2 * 1024 * 1024:
            await msg.reply_text("That voice note is too long. Please keep it under a minute.")
            return
        await ctx.bot.send_chat_action(update.effective_chat.id, "typing")
        data = bytes(await (await media.get_file()).download_as_bytearray())
        await self.dispatcher.deliver(await self.handle_voice(self._cid(update), data, media.mime_type or "audio/ogg"))

    async def handle_voice(self, cid: str, data: bytes, mime: str) -> list[Outbound]:
        from vrm.channels.speech import SpeechUnavailable
        try:
            transcript, _ = await self.speech.transcribe(data, mime)
        except SpeechUnavailable as e:
            return [Outbound("customer", f"{e} You can also type your message.", cid)]
        return await self.engine.on_text(cid, transcript[:2000], kind="voice")

    async def briefing(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        if not self._is_rm(update):
            return
        await update.message.reply_text(self.engine.briefing())

    async def case(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        if not self._is_rm(update) or not ctx.args:
            return
        rows = self.engine.store.timeline(ctx.args[0])
        lines = [f"{r['created_at'][11:16]} {r['direction']:>6} {r['kind']}: {r['text']}" for r in rows[-30:]]
        await update.message.reply_text("\n".join(lines) or "No such case.")

    async def myid(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        await update.message.reply_text(f"Your chat ID is {update.effective_chat.id}")

    # ---- delivery -----------------------------------------------------------
    async def status(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        await update.message.reply_text(self.status_text(self._cid(update)), parse_mode="HTML")

    def status_text(self, cid: str) -> str:
        """The customer's progress: the same steps and documents as the web chat's side panel."""
        case = self.engine.store.get_case(cid)
        if not case:
            return "You have no application here yet. Send /start to find yours."
        p = self.engine.progress(case)
        step = {"done": "\u2705", "current": "\u23f3", "todo": "\u25ab\ufe0f"}
        doc = {"received": "\u2705", "checking": "\U0001f50e", "pending": "\u25ab\ufe0f", "partial": "\u25d0",
               "resend": "\u26a0\ufe0f"}
        e = lambda t: html.escape(str(t), quote=False)  # noqa: E731
        ref = f"Loan application {p['application_no']}" if p.get("application_no") else f"Ref {p['urid']}"
        lines = [f"<b>{e(p['product'] or 'Your application')}</b>", e(ref), ""]
        lines += [f"{step[s['status']]} {e(s['label'])}" + (f" \u2014 {e(s['detail'])}" if s.get("detail") else "")
                  for s in p["steps"]]
        if p["documents"]:
            lines += ["", "<b>Documents</b>"]
            lines += [f"{doc[d['status']]} {e(d['name'])}" + ("" if d["status"] in ("pending", "received") else
                                                               f" \u2014 {e(d['note'])}") for d in p["documents"]]
        if p.get("more_documents"):
            lines += ["", "<i>A few more documents may be needed, depending on your answers.</i>"]
        if p.get("opted_out"):
            lines += ["", "<i>Reminders are off because you sent STOP. Send START to resume.</i>"]
        return "\n".join(lines)

    async def help_command(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        await update.message.reply_text(
            "I collect the documents and details for your loan application.\n\n"
            "\u2022 Send each document as a clear photo or PDF, right here.\n"
            "\u2022 Answer my questions by typing, tapping a button or sending a voice note.\n"
            "\u2022 Ask me anything about your application at any time.\n\n"
            "/status \u2014 your progress and documents\n/stop \u2014 stop reminders\n"
            "Please never share OTPs, passwords or card details.")

    @staticmethod
    def formatted(text: str) -> str:
        """Telegram HTML: list lines become bullets and "Question n of m" is set in italics."""
        out = []
        for line in html.escape(text, quote=False).split("\n"):
            if re.fullmatch(r"Question \d+ of \d+", line):
                out.append(f"<i>{line}</i>")
            elif line.startswith("- "):
                out.append("\u2022 " + line[2:])
            else:
                out.append(line)
        return "\n".join(out)

    async def send(self, local_id: str, msg: Outbound, *, to_rm: bool) -> None:
        if to_rm:
            await self.app.bot.send_message(int(local_id), self.formatted(f"[Virtual RM] {msg.text}\n(/case {msg.customer_id})"),
                                            parse_mode="HTML")
            return
        markup = None
        if msg.options:
            markup = InlineKeyboardMarkup([[InlineKeyboardButton(l, callback_data=v)] for l, v in msg.options])
        await self.app.bot.send_message(int(local_id), self.formatted(msg.text), reply_markup=markup, parse_mode="HTML")
