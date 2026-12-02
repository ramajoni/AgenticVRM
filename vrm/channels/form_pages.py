"""The application form as a web page (A2UI), for products whose questions are asked on a page, not in chat.

  GET  /forms/{token}           the page (static/form.html)
  GET  /forms/{token}/a2ui      agent-to-renderer messages that draw the form (one JSON message per line)
  POST /forms/{token}/a2ui      the renderer's `action` (submit); replies with more messages

The token is signed (vrm/core/forms.py) and names the case. Only the questions this applicant still needs are shown,
and the answers are checked here before they are saved.
"""
from __future__ import annotations

import json
from pathlib import Path

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse, Response

from vrm.core import forms

JSONL = "application/jsonl"


def _jsonl(messages: list[dict]) -> Response:
    return Response("\n".join(json.dumps(m, ensure_ascii=False) for m in messages) + "\n", media_type=JSONL)


def make_router(engine, dispatcher, secret: str, static: Path) -> APIRouter:
    r = APIRouter()

    def customer(token: str):
        cid = forms.read_token(secret, token) if secret else None
        case = engine.store.get_case(cid) if cid else None
        if not case or not case.product_id:
            raise HTTPException(404, "This link has expired. Please ask for a new one in chat.")
        return cid, case

    @r.get("/forms/{token}", response_class=HTMLResponse)
    async def form_page(token: str) -> str:
        customer(token)
        return (static / "form.html").read_text(encoding="utf-8")

    @r.get("/static/a2ui-renderer.js")
    async def renderer_js() -> Response:
        return Response((static / "a2ui-renderer.js").read_text(encoding="utf-8"), media_type="text/javascript",
                        headers={"Cache-Control": "no-cache"})

    @r.get("/forms/{token}/a2ui")
    async def form_stream(token: str) -> Response:
        """Agent-to-renderer messages that draw the form (one JSON message per line)."""
        cid, case = customer(token)
        fields = engine.form_to_ask(case)
        if case.form_submitted_at or not fields:
            return _jsonl(forms.done_messages("We already have your details. You can close this page."))
        return _jsonl(forms.form_messages(engine.product(case), engine.config_for(case).client.name,
                                          engine.form_prefill(cid), fields))

    @r.post("/forms/{token}/a2ui")
    async def form_action(token: str, request: Request) -> Response:
        """Receives a renderer-to-agent `action` message; replies with agent-to-renderer messages."""
        cid, case = customer(token)
        msg = await request.json()
        action = msg.get("action") if msg.get("version") == forms.VERSION else None
        if not action or action.get("name") != forms.SUBMIT_ACTION or action.get("surfaceId") != forms.SURFACE:
            return _jsonl([forms.error_envelope("UNKNOWN_ACTION", "Unsupported action.")])
        fields = engine.form_to_ask(case)
        clean, errors = forms.validate_submission(engine.product(case), action.get("context") or {},
                                                  engine.clock().date(), fields)
        if errors:
            return _jsonl(forms.error_messages(errors, fields))
        await dispatcher.deliver(await engine.submit_form(cid, clean))  # tell the customer what is still needed
        return _jsonl(forms.done_messages("Your details are saved. Continue in your chat to send the "
                                          "remaining documents."))

    return r
