"""Voice on Sarvam or OpenAI, chosen in the configuration (voice.speech, voice.calls) - no network."""
import asyncio
import base64
import hashlib
import hmac
import json
import time
from types import SimpleNamespace

import pytest
from agents.testing import ScriptedModel, assistant_message
from agents.tool_context import ToolContext
from fastapi import FastAPI
from fastapi.testclient import TestClient

from tests.helpers import FakeLLM
from vrm.channels.dispatch import Dispatcher
from vrm.channels.openai_voice import ATTEMPT_PREFIX, CASE_HEADER, OpenAIVoice, agent_script, transcript_of
from vrm.channels.speech import OpenAISpeech, SarvamSpeech, make_speech
from vrm.console.health import DOWN, ServiceStatus
from vrm.core.config import load_config
from vrm.core.engine import Engine
from vrm.core.store import Store

SECRET = "whsec_" + base64.b64encode(b"test-webhook-secret-0123456789").decode()


def run(coro):
    return asyncio.run(coro)


# ---------------------------------------------------------------- the choice
def test_the_configuration_picks_sarvam_or_openai_for_speech(monkeypatch):
    cfg = load_config("config/sbi_securities_poc.yaml")
    assert (cfg.voice.speech, cfg.voice.calls) == ("sarvam", "sarvam")  # the PoC default
    monkeypatch.setenv("SARVAM_SPEECH_API_KEY", "sk")
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test")
    assert isinstance(make_speech(cfg.voice), SarvamSpeech)
    cfg.voice.speech = "openai"
    assert isinstance(make_speech(cfg.voice), OpenAISpeech)
    monkeypatch.delenv("OPENAI_API_KEY")
    assert make_speech(cfg.voice) is None  # chosen but not set up: voice notes say voice is unavailable


# ---------------------------------------------------------------- OpenAI speech
class FakeAudio:
    def __init__(self):
        self.calls = []

        async def transcribe(**kw):
            self.calls.append(("stt", kw))
            return SimpleNamespace(text="मेरा पैन कार्ड भेज दिया है")

        async def speak(**kw):
            self.calls.append(("tts", kw))
            return SimpleNamespace(content=b"ID3-mp3")
        self.audio = SimpleNamespace(transcriptions=SimpleNamespace(create=transcribe),
                                     speech=SimpleNamespace(create=speak))


def test_openai_speech_hears_any_language_as_english_and_speaks_the_customers_language():
    cfg = load_config("config/sbi_securities_poc.yaml").voice.openai
    client = FakeAudio()
    model = ScriptedModel([[assistant_message(json.dumps({"english": "I have sent my PAN card", "language": "hi-IN"}))],
                           [assistant_message("आपका पैन कार्ड मिल गया है।")]])
    speech = OpenAISpeech(cfg, client=client, model=model)
    assert run(speech.transcribe(b"RIFF....", "audio/wav", "hi-IN")) == ("I have sent my PAN card", "hi-IN")
    stt = client.calls[0][1]
    assert stt["model"] == "gpt-transcribe" and stt["language"] == "hi" and stt["file"][0] == "voice.wav"
    assert run(speech.speak("Your PAN card is received. Open https://x.example/chat", "hi-IN")) == b"ID3-mp3"
    tts = client.calls[1][1]
    assert tts["model"] == "gpt-4o-mini-tts" and tts["voice"] == "coral" and tts["input"] == "आपका पैन कार्ड मिल गया है।"
    assert "Hindi" in tts["instructions"] and "Hindi" in model.calls[1].system_instructions
    assert "Open the link in the chat" in model.calls[1].input[0]["content"]  # links are never read aloud
    run(speech.speak("Your PAN card is received. Open https://x.example/chat", "hi-IN"))
    assert len(client.calls) == 2  # spoken once, then from the cache


# ---------------------------------------------------------------- OpenAI calls
class FakeCalls:
    def __init__(self):
        self.accepted, self.rejected, self.hung_up = [], [], []

    async def accept(self, call_id, **kw):
        self.accepted.append((call_id, kw))

    async def reject(self, call_id, **kw):
        self.rejected.append((call_id, kw))

    async def hangup(self, call_id, **kw):
        self.hung_up.append(call_id)


class FakeDialer:
    name = "Test telephony"

    def __init__(self):
        self.dialled = []

    async def dial(self, phone, sip_uri, headers):
        self.dialled.append((phone, sip_uri, headers))
        return "CA-1"


@pytest.fixture
def v():
    from openai import AsyncOpenAI
    cfg = load_config("config/sbi_securities_poc.yaml")
    cfg.voice.calls = "openai"
    eng = Engine(cfg, Store(":memory:"), FakeLLM())
    client = AsyncOpenAI(api_key="sk-test")
    calls = FakeCalls()
    client.realtime.calls.accept, client.realtime.calls.reject = calls.accept, calls.reject  # webhooks stay real
    client.realtime.calls.hangup = calls.hangup
    voice = OpenAIVoice(eng, Dispatcher(), cfg.voice, project_id="proj_123", webhook_secret=SECRET, client=client)
    case = eng.create_linked_case("LEAD-V", "sample_personal_loan", "Rohan Kapoor", {"employment_type": "salaried"},
                                  phone="919899000001", application_no="SBI-LN-77")
    app = FastAPI()
    app.include_router(voice.router)
    return SimpleNamespace(eng=eng, voice=voice, calls=calls, case=case, http=TestClient(app), cfg=cfg)


def signed(body: dict) -> tuple[bytes, dict]:
    raw = json.dumps(body).encode()
    wid, ts = "wh_1", str(int(time.time()))
    key = base64.b64decode(SECRET[6:])
    sig = base64.b64encode(hmac.new(key, f"{wid}.{ts}.{raw.decode()}".encode(), hashlib.sha256).digest()).decode()
    return raw, {"webhook-id": wid, "webhook-timestamp": ts, "webhook-signature": f"v1,{sig}",
                 "content-type": "application/json"}


def incoming(call_id, headers):
    return {"id": "evt_1", "object": "event", "type": "realtime.call.incoming", "created_at": int(time.time()),
            "data": {"call_id": call_id, "sip_headers": [{"name": k, "value": v} for k, v in headers.items()]}}


def test_the_calling_agent_follows_the_same_script_as_the_sarvam_agent_filled_with_the_case(v):
    script = v.voice.script(v.case.customer_id)
    assert "Ram, a calling assistant for SBI Securities" in script
    assert "The customer being called is Rohan Kapoor" in script and "SBI-LN-77" in script
    assert "{{" not in script and "Paste the prompt" not in script  # only the prompt, every placeholder filled
    assert "Start the call in Hindi" in script and "record_outcome" in script
    v.cfg.voice.openai.agent_prompt = None
    assert "phoning Rohan Kapoor about their Sample Personal Loan" in v.voice.script(v.case.customer_id)


def test_outbound_calls_need_a_telephony_provider_then_go_to_openais_sip_address(v):
    assert run(v.voice.call(v.case.customer_id, "919899000001")) is None
    assert "telephony provider" in v.eng.store.timeline(v.case.customer_id)[-1]["text"]
    v.voice.dialer = FakeDialer()
    assert run(v.voice.call(v.case.customer_id, "919899000001")) == "CA-1"
    phone, sip_uri, headers = v.voice.dialer.dialled[0]
    assert sip_uri == "sip:proj_123@sip.api.openai.com;transport=tls" and list(headers) == [CASE_HEADER]
    token = headers[CASE_HEADER]  # <URID>.<expiry>.<signature>: only this server can make one
    urid, nonce, expires, sig = token.rsplit(".", 3)  # <URID>.<this call's nonce>.<expiry>.<signature>
    assert urid == v.case.urid and v.eng.store.get_case(v.case.customer_id).voice_attempt_id == ATTEMPT_PREFIX + nonce
    assert v.voice._claim(token).customer_id == v.case.customer_id  # the call we placed is claimed once...
    assert v.voice._claim(token) is None  # ...and never again
    assert v.eng.store.get_case(v.case.customer_id).voice_attempt_id is None


def test_an_incoming_call_is_verified_matched_to_its_case_and_accepted_with_the_agent(v, monkeypatch):
    followed = []

    async def follow(call_id, customer_id, agent, outcome):
        followed.append((call_id, customer_id))
    monkeypatch.setattr(v.voice, "follow", follow)

    def call_in(call_id, sip_headers):
        raw, headers = signed(incoming(call_id, sip_headers))
        return v.http.post("/voice/openai/webhook", content=raw, headers=headers).json()

    v.voice.dialer = FakeDialer()
    run(v.voice.call(v.case.customer_id, "919899000001"))  # the call we place carries a signed token
    token = v.voice.dialer.dialled[0][2][CASE_HEADER]
    assert call_in("rtc_1", {CASE_HEADER: token, "From": "<sip:+919899000001@carrier>"}) == {"ok": True}
    call_id, session = v.calls.accepted[0]
    assert call_id == "rtc_1" and session["type"] == "realtime" and session["model"] == "gpt-realtime-2.1"
    assert session["audio"]["output"]["voice"] == "marin" and "Rohan Kapoor" in session["instructions"]
    assert [t["name"] for t in session["tools"]] == ["record_outcome"]
    assert followed == [("rtc_1", v.case.customer_id)]

    urid = v.case.urid  # none of these may hear the customer's details
    past = int(v.eng.clock().timestamp()) - 1
    run(v.voice.call(v.case.customer_id, "919899000001"))  # a newer call is waiting now
    newer = v.voice.dialer.dialled[1][2][CASE_HEADER]
    nonce = newer.split(".")[1]
    for i, header in enumerate([token,  # replayed, and from an earlier call: it cannot answer the newer one
                                urid,  # a bare reference anyone could guess
                                f"{urid}.{nonce}.{past + 99999}.{'0' * 32}",  # forged signature
                                f"{urid}.{nonce}.{past}.{v.voice._sign(urid, nonce, past)}"]):  # expired
        assert "rejected" in call_in(f"rtc_bad{i}", {CASE_HEADER: header}), header
    assert call_in("rtc_4", {"From": "<sip:+919899000001@carrier>"})["rejected"]  # caller ID alone: off by default
    assert len(v.calls.accepted) == 1 and len(v.calls.rejected) == 5
    assert call_in("rtc_newer", {CASE_HEADER: newer}) == {"ok": True}  # the newer call's own token works, once
    assert call_in("rtc_twice", {CASE_HEADER: newer})["rejected"]
    assert len(v.calls.accepted) == 2

    v.cfg.voice.openai.inbound_calls = True  # switched on: answered, but with no application details at all
    assert call_in("rtc_5", {"From": "<sip:+919899000001@carrier>"}) == {"ok": True}
    session = v.calls.accepted[-1][1]
    assert "not been verified" in session["instructions"] and "Rohan" not in session["instructions"]
    assert "SBI-LN-77" not in session["instructions"]
    assert "caller not verified" in v.eng.store.timeline(v.case.customer_id)[-1]["text"]
    assert call_in("rtc_6", {"From": "<sip:+911100000000@carrier>"})["rejected"]  # nobody we know

    raw, headers = signed(incoming("rtc_7", {CASE_HEADER: token}))
    headers["webhook-signature"] = "v1,forged"
    assert v.http.post("/voice/openai/webhook", content=raw, headers=headers).status_code == 401


def test_the_calls_outcome_lands_on_the_case_like_a_sarvam_call(v):
    outcome = {}
    agent = v.voice.agent(v.case.customer_id, outcome)
    tool = agent.tools[0]
    args = json.dumps({"summary": "Agreed to upload PAN and salary slip today.", "document_status": "agreed_to_share",
                       "wants_rm": True, "rm_reason": "Asked about a lower rate."})
    ctx = ToolContext(context=None, tool_name="record_outcome", tool_call_id="call_1", tool_arguments=args)
    reply = run(tool.on_invoke_tool(ctx, args))
    assert reply == "Recorded. Now say goodbye."
    history = [SimpleNamespace(role="assistant", content=[SimpleNamespace(transcript="Namaste, am I speaking with Rohan?")]),
               SimpleNamespace(role="user", content=[SimpleNamespace(transcript="Yes, speaking.", text=None)]),
               SimpleNamespace(role="system", content=[])]
    assert transcript_of(history) == [("agent", "Namaste, am I speaking with Rohan?"), ("user", "Yes, speaking.")]
    run(v.voice.finish(v.case.customer_id, history, outcome, 74.0))
    texts = [r["text"] for r in v.eng.store.timeline(v.case.customer_id)]
    assert any("Agreed to upload PAN and salary slip today." in t for t in texts)
    assert any("Yes, speaking." in t for t in texts)
    assert "Asked about a lower rate." in " ".join(v.eng.store.get_case(v.case.customer_id).rm_reasons)


def test_an_outbound_call_that_never_connects_counts_as_unanswered(v):
    v.voice.dialer = FakeDialer()
    run(v.voice.call(v.case.customer_id, "919899000001"))
    assert run(v.voice.reconcile()) == 0  # still ringing
    v.voice._placed[v.case.customer_id] -= __import__("datetime").timedelta(minutes=11)
    assert run(v.voice.reconcile()) == 1
    assert v.eng.store.get_case(v.case.customer_id).voice_attempt_id is None


def test_the_console_says_what_openai_calls_still_need(v):
    row = run(ServiceStatus(v.eng, voice=v.voice).voice_check())
    assert row["status"] == DOWN and "TELEPHONY_PROVIDER" in row["detail"] and row["name"] == "OpenAI Realtime calls"


def test_agent_script_takes_only_the_prompt_between_the_lines(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "config" / "voice").mkdir(parents=True)
    f = tmp_path / "config" / "voice" / "agent.md"
    f.write_text("How to paste this.\n\n---\nHello {{user_name}}, about {{ missing }}.\n---\n\nVariables: ...")
    assert agent_script("config/voice/agent.md", {"user_name": "Neha"}) == "Hello Neha, about ."
    (tmp_path / ".env").write_text("OPENAI_API_KEY=sk-secret")
    with pytest.raises(ValueError):  # the script goes to the AI as instructions: never any other file
        agent_script(tmp_path / ".env", {})


@pytest.mark.parametrize("path", [".env", "config/voice/../../.env", "/etc/passwd", "C:/x/config/voice/a.md",
                                  "config/voice/a.txt", "config\\voice\\..\\..\\.env", "\\\\server\\share\\a.md"])
def test_the_configuration_refuses_a_calling_script_outside_config_voice(path):
    from vrm.core.config import OpenAIVoiceConfig
    with pytest.raises(ValueError):
        OpenAIVoiceConfig(agent_prompt=path)
    assert OpenAIVoiceConfig(agent_prompt="config/voice/sbi_ram_agent.md").agent_prompt
