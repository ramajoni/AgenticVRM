"""Talk to your Sarvam agent with the same variables a Virtual RM call would give it.

    python scripts/talk_to_agent.py                          # voice: your microphone and speakers
    python scripts/talk_to_agent.py --text                   # type instead of speaking
    python scripts/talk_to_agent.py --say "Hello"            # one message, print the reply, exit
    python scripts/talk_to_agent.py --greeting 20            # no microphone: record what the agent says first
    python scripts/talk_to_agent.py --case wa:919800000002 --db demo.db   # variables from a real case

--text and --say need an agent with a chat channel; a voice-only agent answers 404 for them.

Without --case, a sample new lead (Ravi Sharma, Personal Loan, no documents yet) is used.
Reads SARVAM_API_KEY, SARVAM_ORG_ID, SARVAM_WORKSPACE_ID, SARVAM_APP_ID and optional SARVAM_APP_VERSION
from the environment or .env. Needs: pip install "sarvam-conv-ai-sdk[all]" (PyAudio is only for voice).
"""
from __future__ import annotations

import argparse
import asyncio
import base64
import os
import re
import sys
import wave
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from pydantic import SecretStr  # noqa: E402
from sarvam_conv_ai_sdk import (  # noqa: E402
    AsyncSamvaadAgent, InteractionConfig, InteractionType, Role, ServerTextMsg, ServerTranscriptMsg,
)
from sarvam_conv_ai_sdk.messages.types import MsgStatus, UserIdentifierType  # noqa: E402

from vrm.channels.voice import build_agent_variables  # noqa: E402
from vrm.core.config import load_config  # noqa: E402
from vrm.core.engine import Engine  # noqa: E402
from vrm.core.store import Store  # noqa: E402

SAMPLE = ("wa:919800000002", "Ravi Sharma", "personal_loan")


def env() -> dict[str, str]:
    values = {}
    path = ROOT / ".env"
    if path.exists():
        for line in path.read_text(encoding="utf-8").splitlines():
            if "=" in line and not line.lstrip().startswith("#"):
                key, value = line.split("=", 1)
                values[key.strip()] = re.sub(r"\s+#.*$", "", value).strip()
    return values | {k: v for k, v in os.environ.items() if k.startswith("SARVAM_")}


def case_variables(args) -> tuple[str, dict[str, str]]:
    cfg = load_config(ROOT / args.config)
    engine = Engine(cfg, Store(ROOT / args.db if args.case else ":memory:"), llm=None)
    cid = args.case
    if not cid:
        cid, name, product = SAMPLE
        engine.open_crm_case(cid, name, product, crm_id="sample")
    elif not engine.store.get_case(cid):
        sys.exit(f"No case {cid} in {args.db}.")
    return cid, build_agent_variables(engine, cfg.voice, cid)


async def run(args) -> None:
    e = env()
    missing = [k for k in ("SARVAM_API_KEY", "SARVAM_ORG_ID", "SARVAM_WORKSPACE_ID", "SARVAM_APP_ID") if not e.get(k)]
    if missing:
        sys.exit(f"Set {', '.join(missing)} in .env")
    cid, variables = case_variables(args)
    print(f"Case {cid}; agent variables: {variables}\n")
    voice = not (args.text or args.say)
    config = InteractionConfig(
        org_id=e["SARVAM_ORG_ID"], workspace_id=e["SARVAM_WORKSPACE_ID"], app_id=e["SARVAM_APP_ID"],
        version=int(e["SARVAM_APP_VERSION"]) if e.get("SARVAM_APP_VERSION") else None,
        user_identifier_type=UserIdentifierType.CUSTOM, user_identifier=f"vrm-test-{cid}",
        interaction_type=InteractionType.CALL if voice else InteractionType.CHAT,
        sample_rate=16000, agent_variables=variables,
    )
    reply_done = asyncio.Event()
    streaming = False

    async def on_text(msg) -> None:  # chat mode: streamed chunks, then a full message
        nonlocal streaming
        if isinstance(msg, ServerTextMsg):
            print(f"Agent: {msg.text}" if not streaming else "")
            streaming = False
            reply_done.set()
            return
        if not streaming:
            print("Agent: ", end="")
            streaming = True
        print(msg.text, end="", flush=True)
        if msg.status != MsgStatus.PENDING:
            print()
            streaming = False
            reply_done.set()

    async def on_transcript(msg: ServerTranscriptMsg) -> None:  # voice mode
        print(f"{'You' if msg.role == Role.USER else 'Agent'}: {msg.content}")

    heard = bytearray()
    heard_rate = 16000

    async def on_audio(msg) -> None:  # --greeting: keep the agent's audio instead of playing it
        nonlocal heard_rate
        heard.extend(base64.b64decode(msg.audio_base64 or ""))
        heard_rate = msg.sample_rate or heard_rate

    audio = None
    if voice and not args.greeting:
        from sarvam_conv_ai_sdk import AsyncDefaultAudioInterface
        audio = AsyncDefaultAudioInterface(input_sample_rate=16000)
    said: list[str] = []

    async def on_voice_text(msg) -> None:  # voice mode: what the agent is saying, as text
        if isinstance(msg, ServerTextMsg):
            print(f"Agent: {msg.text}")
        else:
            said.append(msg.text)
            if msg.status != MsgStatus.PENDING:
                print(f"Agent: {''.join(said)}")
                said.clear()

    agent = AsyncSamvaadAgent(api_key=SecretStr(e["SARVAM_API_KEY"]), config=config, audio_interface=audio,
                              text_callback=on_voice_text if voice else on_text,
                              transcript_callback=on_transcript if voice else None,
                              audio_callback=on_audio if args.greeting else None)
    try:
        await agent.start()
    except Exception as exc:
        if "404" in str(exc) and not voice:
            sys.exit("This agent has no chat channel (voice only). Use voice mode or --greeting.")
        raise
    try:
        if not await agent.wait_for_connect(timeout=15):
            sys.exit("Could not connect to the agent.")
        print(f"Connected (interaction {agent.get_interaction_id()}).")
        if args.greeting:
            silence = b"\0" * 640  # 20 ms of 16 kHz mono PCM16: the caller stays quiet
            for _ in range(int(args.greeting * 50)):
                if not agent.is_connected():
                    break
                await agent.send_audio(silence)
                await asyncio.sleep(0.02)
            out = Path(args.out)
            with wave.open(str(out), "wb") as w:
                w.setnchannels(1), w.setsampwidth(2), w.setframerate(heard_rate)
                w.writeframes(bytes(heard))
            print(f"Agent audio: {len(heard) / 2 / heard_rate:.1f}s saved to {out.resolve()}")
        elif voice:
            print("Speak now. Ctrl+C to hang up.")
            await agent.wait_for_disconnect()
        elif args.say:
            try:  # the agent may greet first
                await asyncio.wait_for(reply_done.wait(), timeout=8)
            except asyncio.TimeoutError:
                pass
            reply_done.clear()
            print(f"You: {args.say}")
            await agent.send_text(args.say)
            await asyncio.wait_for(reply_done.wait(), timeout=45)
        else:
            loop = asyncio.get_running_loop()
            while agent.is_connected():
                line = await loop.run_in_executor(None, input, "")
                if line.strip().lower() in ("quit", "exit"):
                    break
                if line.strip():
                    await agent.send_text(line)
    finally:
        await agent.stop()


def main() -> None:
    p = argparse.ArgumentParser(description="Talk to the Sarvam agent with Virtual RM case variables.")
    p.add_argument("--text", action="store_true", help="type instead of speaking")
    p.add_argument("--say", help="send one message, print the reply, exit")
    p.add_argument("--greeting", type=float, metavar="SECONDS",
                   help="call without a microphone for this long; print and save what the agent says")
    p.add_argument("--out", default="agent_greeting.wav", help="where --greeting saves the agent's audio")
    p.add_argument("--case", help="take the variables from this case id, e.g. wa:919800000002")
    p.add_argument("--db", default=os.environ.get("VRM_DB", "vrm.db"))
    p.add_argument("--config", default=os.environ.get("VRM_CONFIG", "config/northstar_finance.yaml"))
    try:
        asyncio.run(run(p.parse_args()))
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
