"""A mock receiving system for the PoC, served by the same process at /mock/destination.

It behaves like a careful real one: it requires its API key and an Idempotency-Key, checks the package
shape, stores each package once and acknowledges replays with the same ack id. Its mode can be switched
to exercise the delivery service's failure handling:
  ok       accept and acknowledge
  fail     answer 503 (the sender should retry)
  reject   answer 422 (the sender should not retry; the case goes to the RM)
  timeout  store the package, then answer too late (the sender must check before resending)
  no_ack   answer 200 without an ack id (not a delivery)
"""
from __future__ import annotations

import asyncio
import hmac
import json
import secrets
from datetime import datetime, timezone

from fastapi import APIRouter, Header, HTTPException, Request
from pydantic import BaseModel

REQUIRED = ("urid", "product", "config_version", "applicant", "documents", "validation_summary")
SCHEMA = """CREATE TABLE IF NOT EXISTS mock_destination (
    idempotency_key TEXT PRIMARY KEY, urid TEXT NOT NULL, ack_id TEXT NOT NULL, payload TEXT NOT NULL, received_at TEXT NOT NULL)"""


class ModeIn(BaseModel):
    mode: str
    delay_seconds: float = 20


def make_router(db, api_key: str) -> APIRouter:
    db.execute(SCHEMA)
    db.commit()
    state = {"mode": "ok", "delay_seconds": 20.0}
    r = APIRouter(prefix="/mock/destination")

    def auth(key: str) -> None:
        if not hmac.compare_digest(key or "", api_key):
            raise HTTPException(401, "invalid API key")

    def stored(key: str):
        return db.execute("SELECT * FROM mock_destination WHERE idempotency_key=?", (key,)).fetchone()

    @r.post("/packages", status_code=201)
    async def receive(request: Request, x_api_key: str = Header(default=""),
                      idempotency_key: str = Header(default="")) -> dict:
        auth(x_api_key)
        if not idempotency_key:
            raise HTTPException(400, "Idempotency-Key header is required")
        if (row := stored(idempotency_key)) and state["mode"] not in ("timeout",):
            return {"ack_id": row["ack_id"], "received_at": row["received_at"], "replay": True}
        mode = state["mode"]
        if mode == "fail":
            raise HTTPException(503, "receiving system temporarily unavailable")
        package = await request.json()
        missing = [k for k in REQUIRED if k not in package]
        if mode == "reject" or missing:
            raise HTTPException(422, f"schema check failed: missing {', '.join(missing) or 'required data'}")
        ack = "ACK-" + secrets.token_hex(4).upper()
        if not stored(idempotency_key):
            db.execute("INSERT INTO mock_destination VALUES (?,?,?,?,?)",
                       (idempotency_key, package["urid"], ack, json.dumps(package),
                        datetime.now(timezone.utc).isoformat()))
            db.commit()
        if mode == "timeout":
            await asyncio.sleep(state["delay_seconds"])
        if mode == "no_ack":
            return {"status": "received"}
        return {"ack_id": stored(idempotency_key)["ack_id"], "received_at": stored(idempotency_key)["received_at"]}

    @r.get("/packages/{key}")
    def check(key: str, x_api_key: str = Header(default="")) -> dict:
        auth(x_api_key)
        row = stored(key)
        if not row:
            raise HTTPException(404, "no package with this idempotency key")
        return {"ack_id": row["ack_id"], "urid": row["urid"], "received_at": row["received_at"]}

    @r.get("/packages")
    def list_packages(x_api_key: str = Header(default="")) -> list[dict]:
        auth(x_api_key)
        rows = db.execute("SELECT urid, ack_id, received_at, idempotency_key FROM mock_destination "
                          "ORDER BY received_at DESC LIMIT 100")
        return [dict(row) for row in rows]

    @r.post("/mode")
    def set_mode(body: ModeIn, x_api_key: str = Header(default="")) -> dict:
        auth(x_api_key)
        if body.mode not in ("ok", "fail", "reject", "timeout", "no_ack"):
            raise HTTPException(400, "mode must be ok, fail, reject, timeout or no_ack")
        state.update(mode=body.mode, delay_seconds=body.delay_seconds)
        return dict(state)

    return r
