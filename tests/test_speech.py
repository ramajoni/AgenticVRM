"""Sarvam speech: the exact requests sent (formats confirmed against the live API) - no network."""
import asyncio
import base64
import json

import httpx
import pytest

from vrm.channels.speech import SarvamSpeech, SpeechUnavailable


def fake(status=200, transcript="My name is Ravi Kumar Sharma", language="hi-IN"):
    calls = []

    def handler(req: httpx.Request):
        calls.append(req)
        if status != 200:
            return httpx.Response(status, json={"error": {"message": "No credits available.", "code": "insufficient_quota_error"}})
        if req.url.path == "/speech-to-text":
            return httpx.Response(200, json={"request_id": "r", "transcript": transcript, "language_code": language})
        if req.url.path == "/translate":
            return httpx.Response(200, json={"translated_text": "हिंदी: " + json.loads(req.content)["input"],
                                             "source_language_code": "en-IN"})
        if req.url.path == "/text-to-speech":
            return httpx.Response(200, json={"request_id": "r", "audios": [base64.b64encode(b"ID3-mp3").decode()]})
        return httpx.Response(404)

    return SarvamSpeech("k", http=httpx.AsyncClient(transport=httpx.MockTransport(handler))), calls


def run(coro):
    return asyncio.run(coro)


def test_voice_note_is_transcribed_to_english_with_the_language_detected():
    speech, calls = fake()
    assert run(speech.transcribe(b"RIFFwav", "audio/wav", "xx-XX")) == ("My name is Ravi Kumar Sharma", "hi-IN")
    req = calls[0]
    assert req.url == "https://api.sarvam.ai/speech-to-text" and req.headers["api-subscription-key"] == "k"
    body = req.content.decode("latin-1")
    for field, value in (("model", "saaras:v4"), ("mode", "translate"), ("language_code", "unknown")):
        assert f'name="{field}"\r\n\r\n{value}' in body  # an unsupported language hint falls back to auto-detect
    assert 'filename="voice.wav"' in body


def test_reply_is_translated_then_spoken_and_links_are_not_read_aloud():
    speech, calls = fake()
    audio = run(speech.speak("Fill the form: https://vrm.example/forms/abc then send your PAN.", "hi-IN"))
    assert audio == b"ID3-mp3"
    assert [c.url.path for c in calls] == ["/translate", "/text-to-speech"]
    tr = json.loads(calls[0].content)
    assert tr == {"input": "Fill the form: the link in the chat then send your PAN.", "source_language_code": "en-IN",
                  "target_language_code": "hi-IN", "model": "mayura:v1"}
    tts = json.loads(calls[1].content)
    assert tts["language_code"] == "hi-IN" and tts["model"] == "bulbul:v3" and tts["output_audio_codec"] == "mp3"
    assert tts["text"].startswith("हिंदी: Fill the form")
    run(speech.speak("Fill the form: https://vrm.example/forms/abc then send your PAN.", "hi-IN"))
    assert len(calls) == 2  # cached: no second charge for the same message


def test_english_is_spoken_without_translation():
    speech, calls = fake()
    run(speech.speak("Thanks, I have your PAN card.", "en-IN"))
    assert [c.url.path for c in calls] == ["/text-to-speech"]


@pytest.mark.parametrize("status,words", [(402, "not available right now"), (500, "could not be processed")])
def test_service_failures_become_polite_messages(status, words):
    speech, _ = fake(status=status)
    with pytest.raises(SpeechUnavailable, match=words):
        run(speech.speak("Hello", "en-IN"))
    with pytest.raises(SpeechUnavailable, match=words):
        run(speech.transcribe(b"RIFF", "audio/wav"))


def test_silence_is_not_sent_on_as_a_message():
    speech, _ = fake(transcript="  ")
    with pytest.raises(SpeechUnavailable, match="couldn't hear"):
        run(speech.transcribe(b"RIFF", "audio/wav"))
