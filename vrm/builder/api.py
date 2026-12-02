"""Console API for policy-to-configuration construction (all routes need the console key).

  GET  /api/policies                          drafts and the active configuration version
  POST /api/policies?filename=&uploaded_by=   upload a policy PDF (raw body); the model reads it in the background
  GET  /api/policies/{id}                     review: requirements per product with sources, issues, simulation, config
  PUT  /api/policies/{id}/config              save the reviewer's edit of the generated configuration (YAML)
  POST /api/policies/{id}/issues/{key}/resolve   record the reviewer's decision on an issue
  POST /api/policies/{id}/retry               read the policy again (e.g. after the AI service was unavailable)
  POST /api/policies/{id}/publish             approve and publish: blocked while any blocking issue is open
  POST /api/policies/forms                    a product's form edited in the console: becomes a draft to approve
  GET  /api/policies/agent-questions?source=  the copilot's interview, with suggestions from the source
  POST /api/policies/agent-preview            source + answers -> the agent specification (Markdown)
  GET  /api/policies/agents                   agents saved from the builder
  POST /api/policies/agents                   save one (Markdown, edited or not) under config/agents/
  GET  /api/policies/agents/{id}              one saved agent
"""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import logging
import re
from pathlib import Path
from typing import Literal

import yaml

from fastapi import APIRouter, Depends, Header, HTTPException, Request
from pydantic import BaseModel

from vrm.builder import agent_builder, construction
from vrm.console.accounts import User
from vrm.core.config import FormField, parse_config
from vrm.core.engine import Engine

log = logging.getLogger(__name__)
MAX_PDF_BYTES = 20 * 1024 * 1024


class ConfigIn(BaseModel):
    yaml: str
    by: str = ""  # ignored when signed in: the signed-in username edits


class ResolveIn(BaseModel):
    note: str
    by: str = ""  # ignored when signed in: the signed-in username is recorded


class PublishIn(BaseModel):
    approver: str = ""  # ignored when signed in: the signed-in username approves
    note: str = ""


class AgentIn(BaseModel):
    source: str = "active"            # "active" or "draft:<id>"
    answers: dict = {}
    markdown: str | None = None       # the reviewed (possibly edited) text; built from the answers when absent


class FormEditIn(BaseModel):
    product_id: str
    form_mode: Literal["page", "chat"]
    fields: list[dict]
    by: str = ""


def _dump(model) -> dict | None:
    return model.model_dump() if model is not None else None


def make_router(engine: Engine, console_key: str, *, upload_dir: Path, published_dir: Path,
                extractor=None, accounts=None, agents_dir: Path | None = None) -> APIRouter:
    """extractor(pdf, pages, filename) -> PolicyExtraction; defaults to the engine's AI provider."""
    store = engine.store
    extract = extractor or (lambda pdf, pages, name: engine.llm.extract_policy(pdf, pages, name))
    running: set[asyncio.Task] = set()

    if accounts:
        auth = accounts.require
    else:
        def auth(x_console_key: str = Header(default="")) -> User | None:
            if not console_key or not hmac.compare_digest(x_console_key, console_key):
                raise HTTPException(401, "console key required")
            return None

    def who(user, typed: str) -> str:
        """Maker-checker identity: the signed-in username; a typed name only with the console key (scripts)."""
        return user.username if user and user.is_person else typed.strip()

    r = APIRouter(prefix="/api/policies", dependencies=[Depends(auth)])

    def get(draft_id: int) -> dict:
        draft = store.policy_draft(draft_id)
        if not draft:
            raise HTTPException(404, "no such policy draft")
        return draft

    async def run_extraction(draft_id: int, pdf: bytes, filename: str) -> None:
        draft = store.policy_draft(draft_id)
        try:
            ex = await extract(pdf, draft["pages"], filename)
            store.update_policy_draft(draft_id, engine.clock(), status="draft", extraction=ex.model_dump(),
                                      config_yaml=construction.build_config_yaml(ex, engine.cfg), edited=0, error=None)
        except Exception as e:
            log.exception("policy extraction failed for draft %s", draft_id)
            store.update_policy_draft(draft_id, engine.clock(), status="failed", error=f"{type(e).__name__}: {e}"[:500])

    def start(draft_id: int, pdf: bytes, filename: str) -> None:
        task = asyncio.create_task(run_extraction(draft_id, pdf, filename))
        running.add(task)
        task.add_done_callback(running.discard)

    @r.get("")
    def drafts() -> dict:
        return {"drafts": store.policy_drafts(), "active_version": engine.cfg.version}

    @r.post("", status_code=202)
    async def upload(request: Request, filename: str = "policy.pdf", uploaded_by: str = "",
                     user=Depends(auth)) -> dict:
        pdf = await request.body()
        if len(pdf) > MAX_PDF_BYTES:
            raise HTTPException(413, "The PDF is larger than 20 MB.")
        if not pdf.startswith(b"%PDF"):
            raise HTTPException(400, "This is not a PDF file.")
        try:
            pages = construction.page_texts(pdf)
        except Exception:
            raise HTTPException(400, "The PDF could not be read.")
        if not any(p.strip() for p in pages):
            raise HTTPException(422, "The PDF has no text layer (a scan?). Text recognition is not part of this step.")
        sha = hashlib.sha256(pdf).hexdigest()
        upload_dir.mkdir(parents=True, exist_ok=True)
        (upload_dir / f"{sha}.pdf").write_bytes(pdf)
        name = Path(filename).name or "policy.pdf"
        draft_id = store.create_policy_draft(name, sha, pages, who(user, uploaded_by) or None, engine.clock())
        start(draft_id, pdf, name)
        return {"id": draft_id, "status": "extracting", "pages": len(pages)}

    # ---------------------------------------------------------------- agent builder (copilot)
    def source_config(source: str):
        """The configuration an agent is built from, and how to describe it."""
        if source in ("", "active"):
            return engine.cfg, f"the active configuration ({engine.cfg.version})"
        if source.startswith("draft:") and source[6:].isdigit():
            draft = get(int(source[6:]))
            if not draft.get("config_yaml"):
                raise HTTPException(409, "That policy has not been read yet.")
            try:
                return parse_config(draft["config_yaml"]), f"the policy {draft['filename']} (draft {draft['id']})"
            except Exception as e:
                raise HTTPException(422, f"That draft's configuration is not valid yet: {str(e)[:200]}")
        raise HTTPException(400, "source must be 'active' or 'draft:<id>'")

    @r.get("/agent-questions")
    def agent_questions(source: str = "active") -> dict:
        cfg, label = source_config(source)
        facts = {"products": len(cfg.products), "documents": sum(len(p.documents) for p in cfg.products.values()),
                 "fields": sum(len(p.form_fields) for p in cfg.products.values())}
        return {"source": source, "label": label, "facts": facts, "questions": agent_builder.questions(cfg)}

    @r.post("/agent-preview")
    def agent_preview(body: AgentIn) -> dict:
        cfg, label = source_config(body.source)
        try:
            answers = agent_builder.resolve(cfg, body.answers)
        except ValueError as e:
            raise HTTPException(422, str(e))
        return {"answers": answers, "markdown": agent_builder.build_markdown(cfg, answers, label, engine.clock())}

    @r.get("/agents")
    def agents() -> list[dict]:
        return store.agent_specs()

    @r.get("/agents/{spec_id}")
    def agent(spec_id: int) -> dict:
        spec = store.agent_spec(spec_id)
        if not spec:
            raise HTTPException(404, "no such agent")
        return spec

    @r.post("/agents", status_code=201)
    def save_agent(body: AgentIn, user=Depends(auth)) -> dict:
        cfg, label = source_config(body.source)
        try:
            answers = agent_builder.resolve(cfg, body.answers)
        except ValueError as e:
            raise HTTPException(422, str(e))
        markdown = (body.markdown or "").strip() or agent_builder.build_markdown(cfg, answers, label, engine.clock())
        if len(markdown) > 200_000:
            raise HTTPException(413, "That agent file is too long.")
        name = (answers.get("name") or "agent").strip()[:60]
        spec_id = store.add_agent_spec(name, answers["kind"], body.source, answers, markdown + "\n",
                                       who(user, "") or None, engine.clock())
        path = None
        if agents_dir:
            agents_dir.mkdir(parents=True, exist_ok=True)
            path = (agents_dir / f"{agent_builder.slug(name)}-{answers['kind']}-{spec_id}.md").resolve()
            if path.parent != agents_dir.resolve():
                raise HTTPException(422, "That agent file name is not allowed.")
            path.write_text(markdown + "\n", encoding="utf-8")
            store.set_agent_spec_path(spec_id, str(path))
        return {"id": spec_id, "name": name, "path": str(path) if path else None}

    @r.post("/forms", status_code=201)
    def edit_form(body: FormEditIn, user=Depends(auth)) -> dict:
        """The active configuration with one product's form replaced: a draft that someone else must approve."""
        by = who(user, body.by)
        if not by:
            raise HTTPException(400, "Say who made the change.")
        source = getattr(engine.cfg, "_source", None) or store.config_content(engine.cfg.version)
        data = yaml.safe_load(source or "")
        if not data or body.product_id not in data.get("products", {}):
            raise HTTPException(404, "no such product in the active configuration")
        fields, seen = [], set()
        for raw in body.fields:
            try:
                f = FormField.model_validate(raw)
            except Exception as e:
                raise HTTPException(422, f"Field {raw.get('label') or raw.get('id') or '?'}: {str(e)[:200]}")
            if not re.fullmatch(r"[a-z][a-z0-9_]{0,40}", f.id) or f.id in seen:
                raise HTTPException(422, f"Field id {f.id!r} must be unique, lower-case letters, digits and _.")
            if f.type == "choice" and not f.options:
                raise HTTPException(422, f"{f.label}: a choice needs options.")
            seen.add(f.id)
            fields.append(f.model_dump(exclude_defaults=True))
        product = data["products"][body.product_id]
        product["form_mode"], product["form_fields"] = body.form_mode, fields
        text = yaml.safe_dump(data, sort_keys=False, allow_unicode=True, width=120)
        now = engine.clock()
        draft_id = store.create_policy_draft(f"Form edit: {product.get('name', body.product_id)}",
                                             hashlib.sha256(text.encode()).hexdigest(), [], by, now)
        store.update_policy_draft(draft_id, now, status="draft", config_yaml=text, edited=1, editors=[by])
        return {"id": draft_id, "status": "draft"}

    @r.get("/{draft_id}")
    def detail(draft_id: int) -> dict:
        return construction.review(get(draft_id)) | {"active_version": engine.cfg.version}

    @r.post("/{draft_id}/retry", status_code=202)
    async def retry(draft_id: int) -> dict:  # async: it starts a task on the server's event loop
        draft = get(draft_id)
        if draft["status"] not in ("failed", "draft"):
            raise HTTPException(409, f"Cannot re-read a {draft['status']} draft.")
        pdf = (upload_dir / f"{draft['sha256']}.pdf").read_bytes()
        store.update_policy_draft(draft_id, engine.clock(), status="extracting", error=None)
        start(draft_id, pdf, draft["filename"])
        return {"id": draft_id, "status": "extracting"}

    @r.put("/{draft_id}/config")
    def save_config(draft_id: int, body: ConfigIn, user=Depends(auth)) -> dict:
        draft = get(draft_id)
        if draft["status"] != "draft":
            raise HTTPException(409, f"Only a draft can be edited (this one is {draft['status']}).")
        editor = who(user, body.by) or "console key"
        editors = draft["editors"] + ([editor] if editor not in draft["editors"] else [])
        store.update_policy_draft(draft_id, engine.clock(), config_yaml=body.yaml, edited=1, editors=editors)
        return construction.review(get(draft_id))

    @r.post("/{draft_id}/issues/{key}/resolve")
    def resolve(draft_id: int, key: str, body: ResolveIn, user=Depends(auth)) -> dict:
        draft = get(draft_id)
        if draft["status"] != "draft":
            raise HTTPException(409, "Only a draft's issues can be resolved.")
        decided_by = who(user, body.by)
        if not body.note.strip() or not decided_by:
            raise HTTPException(400, "Say who decided and what was decided.")
        if key not in {i["key"] for i in construction.review(draft)["issues"]}:
            raise HTTPException(404, "no such issue")
        resolutions = draft["resolutions"] | {key: {"note": body.note.strip(), "by": decided_by,
                                                    "at": engine.clock().isoformat()}}
        store.update_policy_draft(draft_id, engine.clock(), resolutions=resolutions)
        return construction.review(get(draft_id))

    @r.post("/{draft_id}/publish")
    def publish(draft_id: int, body: PublishIn, user=Depends(auth)) -> dict:
        draft = get(draft_id)
        if draft["status"] != "draft":
            raise HTTPException(409, f"Only a draft can be published (this one is {draft['status']}).")
        approver = who(user, body.approver)
        if not approver:
            raise HTTPException(400, "Name the approver.")
        makers = {draft.get("uploaded_by") or "", *draft["editors"], *(r.get("by", "") for r in draft["resolutions"].values())}
        if approver.lower() in {m.lower() for m in makers if m}:
            raise HTTPException(409, "The approver must be someone other than the person who uploaded the policy, "
                                     "edited this draft or decided its issues.")
        current = construction.review(draft)
        if current["blocking_open"]:
            raise HTTPException(409, f"{current['blocking_open']} blocking issue(s) are still open.")
        now = engine.clock()
        text = construction.publish_yaml(draft, approver, body.note, now)
        try:
            cfg = parse_config(text)
        except Exception as e:
            raise HTTPException(422, f"The configuration is not valid: {str(e)[:300]}")
        if _dump(cfg.destination) != _dump(engine.cfg.destination):  # where packages and which secret go
            raise HTTPException(409, "A policy draft cannot change the receiving system (destination). Change it in the "
                                     "server's configuration file instead.")
        path = construction.save_published(text, cfg.version, published_dir)
        engine.activate(cfg)
        store.set_setting("active_config_version", cfg.version)
        store.update_policy_draft(draft_id, now, status="published", approved_by=approver,
                                  approval_note=body.note.strip(), published_version=cfg.version)
        log.info("policy draft %s published as %s by %s", draft_id, cfg.version, approver)
        return {"version": cfg.version, "path": str(path), "products": list(cfg.products)}

    return r
