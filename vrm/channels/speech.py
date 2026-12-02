"""Speech in the chat: voice notes in (speech-to-text) and spoken replies out (text-to-speech), on Sarvam or OpenAI.

`voice.speech` in the configuration picks one (make_speech). Both behave the same: a voice note in any supported
Indian language becomes English for the Virtual RM plus the detected language, and replies are spoken in the
customer's language (translated from English first). Links are never read aloud.

Sarvam (SarvamSpeech):

  POST https://api.sarvam.ai/speech-to-text   multipart: file, model=saaras:v4, mode, language_code
       -> {"transcript", "language_code"}
  POST https://api.sarvam.ai/translate         {"input", "source_language_code", "target_language_code", "model"}
       -> {"translated_text"}
  POST https://api.sarvam.ai/text-to-speech    {"text", "language_code", "model": "bulbul:v3", "output_audio_codec"}
       -> {"audios": [base64]}
All with the header api-subscription-key = SARVAM_SPEECH_API_KEY (the speech key, not the voice-agent key).

Voice notes are transcribed in "translate" mode: whatever Indian language the customer speaks, the Virtual RM gets
English (names stay in Latin script for PAN matching) plus the detected language.

OpenAI (OpenAISpeech): the transcription model (voice.openai.speech_to_text) hears the note, a Translator agent (OpenAI
Agents SDK) turns it into English and names its language, and the speech model (voice.openai.text_to_speech) voices
replies after the same agent translates them. Uses OPENAI_API_KEY.
"""
from __future__ import annotations

import base64
import logging
import os
import re
from collections import OrderedDict

import httpx
from pydantic import BaseModel, Field

log = logging.getLogger(__name__)
BASE = "https://api.sarvam.ai"
LANGUAGES = {"en-IN", "hi-IN", "bn-IN", "gu-IN", "kn-IN", "ml-IN", "mr-IN", "od-IN", "pa-IN", "ta-IN", "te-IN"}
URL_RE = re.compile(r"https?://\S+")


class SpeechUnavailable(Exception):
    """The speech service could not do it (no credits, outage, rejected audio); the message is customer-safe."""


class SarvamSpeech:
    label = "Sarvam speech"
    def __init__(self, api_key: str, *, stt_model: str = "saaras:v4", stt_mode: str = "translate",
                 tts_model: str = "bulbul:v3", speaker: str | None = None, translate_model: str = "mayura:v1",
                 http: httpx.AsyncClient | None = None):
        self.api_key = api_key
        self.stt_model, self.stt_mode = stt_model, stt_mode
        self.tts_model, self.speaker, self.translate_model = tts_model, speaker, translate_model
        self.http = http or httpx.AsyncClient(timeout=60)
        self._cache: OrderedDict[tuple[str, str], bytes] = OrderedDict()  # (text, language) -> mp3

    @classmethod
    def from_env(cls) -> "SarvamSpeech | None":
        key = os.environ.get("SARVAM_SPEECH_API_KEY")
        return cls(key, speaker=os.environ.get("SARVAM_TTS_SPEAKER") or None) if key else None

    async def _post(self, path: str, **kwargs) -> dict:
        try:
            r = await self.http.post(f"{BASE}{path}", headers={"api-subscription-key": self.api_key}, **kwargs)
        except httpx.HTTPError as e:
            log.warning("Sarvam %s request failed: %s", path, e)
            raise SpeechUnavailable("The voice service could not be reached.") from e
        if r.status_code >= 400:
            log.warning("Sarvam %s refused (%s): %s", path, r.status_code, r.text[:300])
            if r.status_code in (402, 403, 429):
                raise SpeechUnavailable("Voice is not available right now. Please type instead.")
            raise SpeechUnavailable("That could not be processed. Please try again or type instead.")
        return r.json()

    # ---------------------------------------------------------------- speech -> text
    async def transcribe(self, audio: bytes, media_type: str = "audio/wav",
                         language: str = "unknown") -> tuple[str, str | None]:
        """(English transcript, detected language code) for a voice note in any supported language."""
        data = {"model": self.stt_model, "mode": self.stt_mode,
                "language_code": language if language in LANGUAGES else "unknown"}
        body = await self._post("/speech-to-text", files={"file": ("voice.wav", audio, media_type)}, data=data)
        transcript = (body.get("transcript") or "").strip()
        if not transcript:
            raise SpeechUnavailable("I couldn't hear anything in that recording.")
        return transcript, body.get("language_code")

    # ---------------------------------------------------------------- text -> speech
    async def translate(self, text: str, target: str, source: str = "en-IN") -> str:
        parts, out = _chunks(text, 1000), []
        for part in parts:
            body = await self._post("/translate", json={"input": part, "source_language_code": source,
                                                        "target_language_code": target, "model": self.translate_model})
            out.append(body.get("translated_text") or "")
        return " ".join(out).strip()

    async def speak(self, text: str, language: str = "en-IN") -> bytes:
        """MP3 audio of the text, spoken in `language` (translated from English first when needed)."""
        language = language if language in LANGUAGES else "en-IN"
        spoken = URL_RE.sub("the link in the chat", text).strip()
        key = (spoken, language)
        if key in self._cache:
            self._cache.move_to_end(key)
            return self._cache[key]
        if language != "en-IN":
            spoken = await self.translate(spoken, language)
        request = {"text": spoken[:2500], "language_code": language, "model": self.tts_model,
                   "output_audio_codec": "mp3"}
        if self.speaker:
            request["speaker"] = self.speaker
        body = await self._post("/text-to-speech", json=request)
        audios = body.get("audios") or []
        if not audios:
            raise SpeechUnavailable("No audio came back. Please try again.")
        audio = base64.b64decode(audios[0])
        self._cache[key] = audio
        if len(self._cache) > 200:
            self._cache.popitem(last=False)
        return audio


    async def ping(self) -> None:
        """A one-word translation, for the console's live check (it shows the credit state)."""
        await self._post("/translate", json={"input": "ok", "source_language_code": "en-IN",
                                             "target_language_code": "hi-IN", "model": self.translate_model})


LANGUAGE_NAMES = {"en-IN": "English", "hi-IN": "Hindi", "bn-IN": "Bengali", "gu-IN": "Gujarati", "kn-IN": "Kannada",
                  "ml-IN": "Malayalam", "mr-IN": "Marathi", "od-IN": "Odia", "pa-IN": "Punjabi", "ta-IN": "Tamil",
                  "te-IN": "Telugu"}
ISO_639_1 = {"od-IN": "or"}  # the transcription model's language hint; the others are the code's first part


class Heard(BaseModel):
    english: str = Field(description="The voice note in English. Keep names, numbers and IDs exactly as said.")
    language: str = Field(description="The language spoken, as one of: " + ", ".join(sorted(LANGUAGES)))


HEAR = ("You turn a customer's voice note, transcribed as heard, into English for a lender's Virtual RM. Keep names in "
        "Latin script, and numbers, PAN and reference numbers exactly as said. Name the language it was spoken in.")
SAY = ("You translate one message from a lender's Virtual RM into {language} for a customer to hear. Keep names, "
       "numbers, amounts and reference numbers exactly. Natural spoken {language}, no additions. Reply with the "
       "translation only.")


class OpenAISpeech:
    label = "OpenAI speech"

    def __init__(self, cfg, *, client=None, model=None):
        from agents import Agent  # the Translator agent
        if client is None:
            from openai import AsyncOpenAI
            client = AsyncOpenAI()  # reads OPENAI_API_KEY
        self.cfg, self.client = cfg, client  # cfg: OpenAIVoiceConfig
        self.model = model or os.environ.get("OPENAI_MODEL") or "gpt-5.5"  # tests pass an agents Model
        self.hear = Agent(name="Translator", instructions=HEAR, output_type=Heard, model=self.model)
        self.say = Agent(name="Translator", instructions="", model=self.model)
        self._cache: OrderedDict[tuple[str, str], bytes] = OrderedDict()

    @classmethod
    def from_env(cls, cfg) -> "OpenAISpeech | None":
        return cls(cfg) if os.environ.get("OPENAI_API_KEY") else None

    async def _translate_agent(self, agent, text: str):
        from agents import RunConfig, Runner
        try:
            result = await Runner.run(agent, text, run_config=RunConfig(tracing_disabled=True))
        except Exception as e:
            log.warning("OpenAI translation failed: %s", e)
            raise SpeechUnavailable("Voice is not available right now. Please type instead.") from e
        return result.final_output

    # ---------------------------------------------------------------- speech -> text
    async def transcribe(self, audio: bytes, media_type: str = "audio/wav",
                         language: str = "unknown") -> tuple[str, str | None]:
        """(English transcript, detected language code) for a voice note in any supported language."""
        ext = {"audio/wav": "wav", "audio/x-wav": "wav", "audio/mpeg": "mp3", "audio/ogg": "ogg", "audio/webm": "webm",
               "audio/mp4": "m4a"}.get(media_type.split(";")[0], "wav")
        kwargs = {"model": self.cfg.speech_to_text, "file": (f"voice.{ext}", audio, media_type)}
        if language in LANGUAGES:
            kwargs["language"] = ISO_639_1.get(language, language.split("-")[0])
        try:
            r = await self.client.audio.transcriptions.create(**kwargs)
        except Exception as e:
            log.warning("OpenAI speech-to-text failed: %s", e)
            raise SpeechUnavailable("Voice is not available right now. Please type instead.") from e
        heard_text = (getattr(r, "text", "") or "").strip()
        if not heard_text:
            raise SpeechUnavailable("I couldn't hear anything in that recording.")
        heard = await self._translate_agent(self.hear, heard_text)
        lang = heard.language if heard.language in LANGUAGES else None
        return (heard.english or heard_text).strip(), lang

    # ---------------------------------------------------------------- text -> speech
    async def translate(self, text: str, target: str, source: str = "en-IN") -> str:
        agent = self.say.clone(instructions=SAY.format(language=LANGUAGE_NAMES.get(target, target)))
        return str(await self._translate_agent(agent, text)).strip()

    async def speak(self, text: str, language: str = "en-IN") -> bytes:
        """MP3 audio of the text, spoken in `language` (translated from English first when needed)."""
        language = language if language in LANGUAGES else "en-IN"
        spoken = URL_RE.sub("the link in the chat", text).strip()
        key = (spoken, language)
        if key in self._cache:
            self._cache.move_to_end(key)
            return self._cache[key]
        if language != "en-IN":
            spoken = await self.translate(spoken, language)
        try:
            r = await self.client.audio.speech.create(
                model=self.cfg.text_to_speech, voice=self.cfg.tts_voice, input=spoken[:4000], response_format="mp3",
                instructions=f"Speak in {LANGUAGE_NAMES[language]}, warmly and clearly, like a helpful bank "
                             "relationship manager.")
            audio = r.content if isinstance(getattr(r, "content", None), bytes) else await r.aread()
        except Exception as e:
            log.warning("OpenAI text-to-speech failed: %s", e)
            raise SpeechUnavailable("Voice is not available right now. Please type instead.") from e
        if not audio:
            raise SpeechUnavailable("No audio came back. Please try again.")
        self._cache[key] = audio
        if len(self._cache) > 200:
            self._cache.popitem(last=False)
        return audio

    async def ping(self) -> None:
        """A one-word spoken reply, for the console's live check (key, credits, model)."""
        r = await self.client.audio.speech.create(model=self.cfg.text_to_speech, voice=self.cfg.tts_voice, input="OK",
                                                  response_format="mp3")
        if not (r.content if isinstance(getattr(r, "content", None), bytes) else await r.aread()):
            raise RuntimeError("no audio")


def make_speech(voice_cfg):
    """Speech for the chat, from voice.speech: SarvamSpeech (SARVAM_SPEECH_API_KEY) or OpenAISpeech (OPENAI_API_KEY)."""
    if voice_cfg.speech == "openai":
        return OpenAISpeech.from_env(voice_cfg.openai)
    return SarvamSpeech.from_env()


def _chunks(text: str, limit: int) -> list[str]:
    """Split on sentence or line boundaries so each piece fits the translation limit."""
    pieces, current = [], ""
    for sentence in re.split(r"(?<=[.!?\n])\s+", text):
        if len(current) + len(sentence) + 1 > limit and current:
            pieces.append(current)
            current = ""
        current = f"{current} {sentence}".strip() if current else sentence[:limit]
    if current:
        pieces.append(current)
    return pieces or [""]
