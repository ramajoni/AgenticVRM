"""Try the Virtual RM in the terminal, without Telegram. Uses the real AI (OpenAI, through the Agents SDK).

    OPENAI_API_KEY=... python simulate.py

Commands:  /start   /file <path to image or pdf>   /nudge   /briefing   /quit
Anything else is sent as a customer message.
"""
import asyncio
import mimetypes
import sys
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from vrm.core.config import load_config
from vrm.core.engine import Engine
from vrm.core.knowledge import KnowledgeBase
from vrm.core.llm import make_llm
from vrm.core.store import Store

CUSTOMER = "sim:customer"


async def main() -> None:
    cfg = load_config(sys.argv[1] if len(sys.argv) > 1 else "config/northstar_finance.yaml")
    tz = ZoneInfo(cfg.client.timezone)
    offset = timedelta()  # /nudge jumps the clock forward past the idle threshold
    engine = Engine(cfg, Store(":memory:"), make_llm(cfg.client.name, cfg.client.rm_name, KnowledgeBase("config/knowledge")),
                    clock=lambda: datetime.now(tz) + offset)

    def show(msgs):
        for m in msgs:
            tag = "VRM -> customer" if m.to == "customer" else "VRM -> RM"
            print(f"\n[{tag}] {m.text}")
            for label, value in m.options:
                print(f"    ({value}) {label}")

    print(__doc__)
    show(await engine.on_start(CUSTOMER, None))
    while True:
        try:
            line = input("\nyou> ").strip()
        except EOFError:
            break
        if not line:
            continue
        if line == "/quit":
            break
        if line == "/start":
            show(await engine.on_start(CUSTOMER, None))
        elif line == "/briefing":
            print("\n" + engine.briefing())
        elif line == "/nudge":
            offset += timedelta(minutes=cfg.nudge.idle_minutes + 1)
            msgs = await engine.due_nudges()
            show(msgs or [])
            if not msgs:
                print("(no nudge due - outside allowed hours or nothing pending)")
        elif line.startswith("/file "):
            path = line[6:].strip()
            media = mimetypes.guess_type(path)[0] or "application/octet-stream"
            with open(path, "rb") as f:
                show(await engine.on_file(CUSTOMER, f.read(), media, path))
        else:
            show(await engine.on_text(CUSTOMER, line))


if __name__ == "__main__":
    asyncio.run(main())
