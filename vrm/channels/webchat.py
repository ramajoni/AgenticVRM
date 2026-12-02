"""Web chat channel: a ChatGPT-style page at /chat where a customer talks to the Virtual RM in the browser.

  /chat?t=<token>   opens the customer's case from its signed link. The link is the same every time it is sent
                    and opens the same conversation, with its history, in any browser (the link is the key)
  /chat             a new conversation (the customer picks the product)
  /widget.js        the same chat as a button and panel on a lender's site (embedded: /chat?embed=1)

The browser holds an HttpOnly, SameSite=Strict cookie carrying a random session id and its HMAC; the case id is
"wc:<session id>". The cookie is the only key to the conversation, and the signature means a case id seen in the
console cannot be turned into one. Every API call is JSON with an X-VRM-Chat header, so another site cannot post
on the customer's behalf. There is no push: the page polls for new messages, and `relay` (vrm/channels/invites.py) emails
reminders and RM replies so the customer knows to come back.
"""
from __future__ import annotations

import hashlib
import hmac
import logging
import re
import secrets
from pathlib import Path

from fastapi import APIRouter, Cookie, Header, HTTPException, Request, Response
from fastapi.responses import HTMLResponse
from pydantic import BaseModel

from vrm.channels.dispatch import Dispatcher
from vrm.channels.speech import SpeechUnavailable
from vrm.core import links
from vrm.core.engine import Engine, Outbound

log = logging.getLogger(__name__)
COOKIE = "vrm_chat"
ORIGIN_RE = re.compile(r"^https?://[A-Za-z0-9.-]+(:\d+)?$")  # an origin as frame-ancestors takes it
MAX_FILE_BYTES = 10 * 1024 * 1024
MEDIA = {"application/pdf", "image/jpeg", "image/png", "image/webp"}
MAX_VOICE_BYTES = 2 * 1024 * 1024  # about 60 seconds of 16 kHz mono WAV
SHOWN = {"text", "voice", "file", "form", "choice", "outreach", "nudge", "rm", "bot"}  # bot: written by a bot  # timeline kinds the customer sees


class StartIn(BaseModel):
    token: str | None = None


class TextIn(BaseModel):
    text: str


class ChoiceIn(BaseModel):
    value: str


class WebChatChannel:
    prefix = "wc"

    def __init__(self, engine: Engine, dispatcher: Dispatcher, secret: str, *, secure_cookie: bool = False,
                 page: Path | None = None, speech=None, relay=None, widget_origins: list[str] | None = None):
        if not secret:
            raise ValueError("the web chat needs a secret to sign sessions")
        self.engine, self.dispatcher, self.speech = engine, dispatcher, speech  # speech: SarvamSpeech or None
        self.relay = relay  # async relay(Outbound): reminders and RM replies by email (LinkMailer.relay)
        self.style = None   # async style(text, channel) -> text: the spoken form for voice (ChannelStyle.render)
        self.secret, self.secure_cookie = secret.encode(), secure_cookie
        self.page = page or Path(__file__).resolve().parents[2] / "static" / "chat.html"
        self.static = self.page.parent
        # sites allowed to show the chat in the widget's frame (WIDGET_ORIGINS); this server's own pages always may
        self.frame_ancestors = " ".join(["'self'"] + [o for o in (widget_origins or []) if ORIGIN_RE.match(o)])
        self.router = APIRouter()
        r = self.router
        r.add_api_route("/chat", self.chat_page, methods=["GET"], response_class=HTMLResponse)
        r.add_api_route("/chat/api/session", self.session, methods=["POST"])
        r.add_api_route("/chat/api/messages", self.messages, methods=["GET"])
        r.add_api_route("/chat/api/text", self.text, methods=["POST"])
        r.add_api_route("/chat/api/choice", self.choice, methods=["POST"])
        r.add_api_route("/chat/api/file", self.file, methods=["POST"])
        r.add_api_route("/chat/api/voice", self.voice, methods=["POST"])
        r.add_api_route("/chat/api/speak", self.speak, methods=["GET"])
        r.add_api_route("/widget.js", self.widget_js, methods=["GET"])
        r.add_api_route("/widget/demo", self.widget_demo, methods=["GET"], response_class=HTMLResponse)

    # ---------------------------------------------------------------- outbound: messages already sit in the timeline
    async def send(self, local_id: str, msg: Outbound, *, to_rm: bool) -> None:
        """The page polls the timeline, so nothing is pushed; reminders and RM replies can follow by email."""
        if self.relay and not to_rm:
            await self.relay(msg)

    # ---------------------------------------------------------------- sessions
    def _sign(self, sid: str) -> str:
        return f"{sid}.{hmac.new(self.secret, sid.encode(), hashlib.sha256).hexdigest()[:32]}"

    def _sid(self, cookie: str | None) -> str | None:
        if not cookie or "." not in cookie:
            return None
        sid, _ = cookie.rsplit(".", 1)
        return sid if hmac.compare_digest(self._sign(sid), cookie) else None

    def _set_cookie(self, response: Response, sid: str) -> None:
        response.set_cookie(COOKIE, self._sign(sid), max_age=30 * 86400, httponly=True, samesite="strict",
                            secure=self.secure_cookie, path="/chat")

    def _cid(self, cookie: str | None, x_vrm_chat: str, session: str = "") -> str:
        """The conversation of this browser: the embedded chat's session header first, else the cookie."""
        if x_vrm_chat != "1":
            raise HTTPException(400, "missing X-VRM-Chat header")
        sid = self._sid(session) or self._sid(cookie)
        if not sid:
            raise HTTPException(401, "no chat session")
        return f"wc:{sid}"

    # ---------------------------------------------------------------- page and API
    def chat_page(self) -> HTMLResponse:
        return HTMLResponse(self.page.read_text(encoding="utf-8"), headers={
            "Cache-Control": "no-cache",
            "Content-Security-Policy": f"frame-ancestors {self.frame_ancestors}"})  # no framing by other sites

    def widget_js(self) -> Response:
        """The script a lender adds to its site: a chat button that opens this chat in a panel (static/widget.js)."""
        return Response((self.static / "widget.js").read_text(encoding="utf-8"), media_type="text/javascript",
                        headers={"Cache-Control": "no-cache"})

    def widget_demo(self) -> HTMLResponse:
        """A sample host page with the widget on it, for demos (static/widget-demo.html)."""
        return HTMLResponse((self.static / "widget-demo.html").read_text(encoding="utf-8"),
                            headers={"Cache-Control": "no-cache"})

    async def session(self, body: StartIn, response: Response, vrm_chat: str | None = Cookie(default=None),
                      x_vrm_chat: str = Header(default=""), x_vrm_session: str = Header(default=""),
                      x_vrm_embed: str = Header(default="")) -> dict:
        """Open (or resume) the conversation; with a case token, bind that case to this browser.

        The embedded chat (the widget's iframe on a lender's site) cannot rely on the cookie: browsers do not send
        a SameSite=Strict cookie inside a frame on another site. It sends X-VRM-Embed: 1, gets its signed session
        back in the reply, keeps it in the frame's own storage and sends it as X-VRM-Session."""
        if x_vrm_chat != "1":
            raise HTTPException(400, "missing X-VRM-Chat header")
        sid = self._sid(x_vrm_session) or self._sid(vrm_chat)
        out: list[Outbound] = []
        if body.token:
            urid = links.read_bind_token(self.secret.decode(), body.token)
            if not urid:
                raise HTTPException(400, "This link is invalid or has expired. Please ask your relationship manager "
                                         "for a new one.")
            case = self.engine.store.get_case_by_urid(urid)
            web = next((a for a in self.engine.store.addresses(case.customer_id) if a.startswith("wc:")), None) \
                if case and case.bound else None
            if sid and case and self.engine.store.case_id(f"wc:{sid}") == case.customer_id:
                pass  # this browser already has this application's chat
            elif web:
                # The application's web chat exists: its link opens it, with the whole history, in any browser.
                self.engine.store.log(case.customer_id, "system", "security",
                                      "Chat link opened in another browser or device", self.engine.clock())
                sid = web[3:]
            else:
                current = self.engine.store.get_case(f"wc:{sid}") if sid else None
                if not sid or (current and current.stage not in ("closed", "delivered")):
                    sid = secrets.token_urlsafe(12)  # a different case: give it its own conversation
                out = self.engine.bind(urid, f"wc:{sid}", None)
        elif not sid or not self.engine.store.get_case(f"wc:{sid}"):
            sid = sid or secrets.token_urlsafe(12)
            out = await self.engine.on_start(f"wc:{sid}", None)
        self._set_cookie(response, sid)
        cid = f"wc:{sid}"
        await self.dispatcher.deliver(out)
        notice = next((m.text for m in out if m.to == "customer" and not self.engine.store.get_case(cid)), None)
        embed = {"session": self._sign(sid)} if x_vrm_embed == "1" else {}  # never in the plain page's replies
        return self._state(cid, after=0) | ({"notice": notice} if notice else {}) | embed

    def messages(self, after: int = 0, vrm_chat: str | None = Cookie(default=None),
                 x_vrm_chat: str = Header(default=""), x_vrm_session: str = Header(default="")) -> dict:
        return self._state(self._cid(vrm_chat, x_vrm_chat, x_vrm_session), after)

    async def text(self, body: TextIn, vrm_chat: str | None = Cookie(default=None),
                   x_vrm_chat: str = Header(default=""), x_vrm_session: str = Header(default="")) -> dict:
        cid = self._cid(vrm_chat, x_vrm_chat, x_vrm_session)
        text = body.text.strip()[:2000]
        if not text:
            raise HTTPException(400, "empty message")
        before = self._last_id(cid)
        await self.dispatcher.deliver(await self.engine.on_text(cid, text))
        return self._state(cid, before)

    async def choice(self, body: ChoiceIn, vrm_chat: str | None = Cookie(default=None),
                     x_vrm_chat: str = Header(default=""), x_vrm_session: str = Header(default="")) -> dict:
        cid = self._cid(vrm_chat, x_vrm_chat, x_vrm_session)
        before = self._last_id(cid)
        label = dict((v, l) for l, v in self.engine.current_options(cid)).get(body.value)
        if label is None:
            raise HTTPException(409, "That option is no longer available.")
        if not body.value.startswith("consent:"):  # consent is logged by the engine itself
            self.engine.store.log(cid, "in", "choice", label, self.engine.clock())
        await self.dispatcher.deliver(await self.engine.on_choice(cid, body.value))
        return self._state(cid, before)

    async def file(self, request: Request, filename: str = "document", vrm_chat: str | None = Cookie(default=None),
                   x_vrm_chat: str = Header(default=""), x_vrm_session: str = Header(default="")) -> dict:
        cid = self._cid(vrm_chat, x_vrm_chat, x_vrm_session)
        media_type = (request.headers.get("content-type") or "").split(";")[0].strip().lower()
        if media_type not in MEDIA:
            raise HTTPException(415, "Please send a photo (JPEG, PNG) or a PDF.")
        data = await request.body()
        if len(data) > MAX_FILE_BYTES:
            raise HTTPException(413, "That file is larger than 10 MB.")
        before = self._last_id(cid)
        await self.dispatcher.deliver(await self.engine.on_file(cid, data, media_type, Path(filename).name[:120]))
        return self._state(cid, before)

    async def voice(self, request: Request, lang: str = "unknown", vrm_chat: str | None = Cookie(default=None),
                    x_vrm_chat: str = Header(default=""), x_vrm_session: str = Header(default="")) -> dict:
        """A recorded voice note (WAV): transcribed, then handled exactly like typed text."""
        cid = self._cid(vrm_chat, x_vrm_chat, x_vrm_session)
        if self.speech is None:
            raise HTTPException(503, "Voice notes are not switched on. Please type, or use the microphone dictation.")
        if (request.headers.get("content-type") or "").split(";")[0].strip().lower() not in ("audio/wav", "audio/x-wav"):
            raise HTTPException(415, "Voice notes must be WAV audio.")
        audio = await request.body()
        if len(audio) > MAX_VOICE_BYTES:
            raise HTTPException(413, "That voice note is too long. Please keep it under a minute.")
        try:
            transcript, language = await self.speech.transcribe(audio, "audio/wav", lang)
        except SpeechUnavailable as e:
            raise HTTPException(503, str(e))
        before = self._last_id(cid)
        await self.dispatcher.deliver(await self.engine.on_text(cid, transcript[:2000], kind="voice"))
        return self._state(cid, before) | {"language": language}

    async def speak(self, id: int, lang: str = "en-IN", vrm_chat: str | None = Cookie(default=None),
                    x_vrm_chat: str = Header(default=""), x_vrm_session: str = Header(default="")) -> Response:
        """An agent or RM message from this conversation, spoken (MP3) in the customer's language."""
        cid = self._cid(vrm_chat, x_vrm_chat, x_vrm_session)
        if self.speech is None:
            raise HTTPException(503, "Spoken replies are not switched on.")
        row = self.engine.store.db.execute("SELECT * FROM events WHERE id=? AND customer_id=?",
                                           (id, self.engine.store.case_id(cid))).fetchone()
        if not row or row["direction"] != "out" or row["kind"] not in ("text", "outreach", "nudge", "rm"):
            raise HTTPException(404, "no such message in this conversation")
        try:
            text = await self.style(row["text"], "voice") if self.style else row["text"]
            audio = await self.speech.speak(text, lang)
        except SpeechUnavailable as e:
            raise HTTPException(503, str(e))
        return Response(audio, media_type="audio/mpeg", headers={"Cache-Control": "private, max-age=3600"})

    # ---------------------------------------------------------------- what the page shows
    def _last_id(self, cid: str) -> int:
        row = self.engine.store.db.execute("SELECT MAX(id) AS m FROM events WHERE customer_id=?",
                                           (self.engine.store.case_id(cid),)).fetchone()
        return row["m"] or 0

    def _state(self, cid: str, after: int) -> dict:
        return conversation_state(self.engine, cid, after)


def last_event_id(engine: Engine, cid: str) -> int:
    row = engine.store.db.execute("SELECT MAX(id) AS m FROM events WHERE customer_id=?",
                                  (engine.store.case_id(cid),)).fetchone()
    return row["m"] or 0


def conversation_state(engine: Engine, cid: str, after: int) -> dict:
    """One conversation as the customer's side sees it (the web chat page, or a bot speaking for the customer):
    the messages after `after`, the buttons on offer, progress, and who is answering (the Virtual RM or a person)."""
    case = engine.store.get_case(cid)
    rows = [r for r in engine.store.timeline(cid) if r["id"] > after
            and r["direction"] in ("in", "out") and r["kind"] in SHOWN]
    product = engine.product(case) if case else None
    cfg = engine.config_for(case) if case else engine.cfg
    return {
        "client": cfg.client.name,
        "case": {"urid": case.urid, "product": product.name if product else None, "status": case.stage,
                 "application_no": case.application_no} if case else None,
        "progress": engine.progress(case) if case else None,
        "messages": [{"id": r["id"], "from": "customer" if r["direction"] == "in" else
                      ("rm" if r["kind"] == "rm" else "agent"), "kind": r["kind"], "text": r["text"],
                      "at": r["created_at"]} for r in rows],
        "last_id": last_event_id(engine, cid),
        "options": [{"label": label, "value": value} for label, value in engine.current_options(cid)],
        "accepts_files": bool(case and case.state in ("collecting", "done")),
        "with_person": case.rm_handler if case else None,  # human to human: the RM answering instead of the bot
    }
