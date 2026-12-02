"""Policy PDF -> conversational configuration: the construction pipeline.

  upload -> page text -> the model reads the policy into a structured draft, citing page and quote for every
  requirement -> deterministic checks -> generated configuration -> sample-applicant simulation -> reviewer
  resolves issues -> approval -> immutable published version, active for new cases (cases in flight keep theirs).

The model proposes; it never publishes. Anything it cannot cite, anything ambiguous or conflicting, and anything
the runtime cannot execute (an unsupported document type, a field the document reader cannot extract, a broken
condition) becomes an issue. Blocking issues stop publication until the reviewer fixes the configuration or
resolves them with a recorded decision.
"""
from __future__ import annotations

import hashlib
import io
import itertools
import re
from datetime import datetime
from pathlib import Path
from typing import Literal, get_args

import yaml
from pydantic import BaseModel, Field

from vrm.core.config import ClientConfig, parse_config
from vrm.core.llm import DocType, ExtractedDocument

SUPPORTED_DOC_TYPES = [t for t in get_args(DocType) if t != "other"]
READABLE_FIELDS = [f for f in ExtractedDocument.model_fields if f not in ("document_type", "readable", "quality_issues")]


# ---------------------------------------------------------------- what the model returns (strict-schema friendly)
class Source(BaseModel):
    page: int = Field(description="1-based page number where the quote appears.")
    quote: str = Field(description="Verbatim text copied from that page (at most ~250 characters).")


class OptionOut(BaseModel):
    value: str = Field(description="snake_case value, e.g. self_employed")
    label: str = Field(description="Label shown to the applicant, e.g. Self-employed")


class ConditionOut(BaseModel):
    field: str = Field(description="id of an applicant_field of the same product")
    values: list[str] = Field(description="option values for which the document applies")


class ApplicantFieldOut(BaseModel):
    id: str = Field(description="snake_case, e.g. employment_type, residential_status")
    question: str = Field(description="Question to ask the applicant in chat")
    options: list[OptionOut]
    source: Source


class InfoFieldOut(BaseModel):
    id: str = Field(description="snake_case, e.g. full_name, date_of_birth, pan_number, loan_amount")
    label: str
    type: Literal["text", "long_text", "number", "date", "choice", "email", "phone", "consent"]
    required: bool
    pattern: str | None = Field(description="Regex the value must match, only if the policy states a format")
    min: float | None
    max: float | None
    options: list[str] = Field(description="Allowed values for type=choice, else empty")
    verify_against: str | None = Field(description="Document field to cross-check, from the allowed list, or null")
    conditions: list[ConditionOut] = Field(description="Empty = asked of every applicant; else only of applicants "
                                                       "matching all of these (e.g. employer name: salaried only)")
    source: Source


class DocumentOut(BaseModel):
    id: str = Field(description="snake_case, unique within the product")
    name: str = Field(description="Name shown to the applicant")
    accepted_types: list[str] = Field(description="Allowed document types from the given list; empty if none fits")
    required_fields: list[str] = Field(description="Fields that must be readable, from the given list")
    months_required: int | None = Field(description="Bank statements: number of months; null if not stated")
    check_expiry: bool
    conditions: list[ConditionOut] = Field(description="Empty = required for every applicant of the product")
    source: Source


class EligibilityOut(BaseModel):
    min_age: int | None
    max_age: int | None
    min_monthly_income: float | None
    source: Source | None


class ProductOut(BaseModel):
    id: str = Field(description="snake_case product or program id")
    name: str
    description: str
    eligibility: EligibilityOut
    applicant_fields: list[ApplicantFieldOut] = Field(
        description="Facts about the applicant that change which documents apply (asked only if unknown)")
    information: list[InfoFieldOut] = Field(description="Information to collect in the application form")
    documents: list[DocumentOut]
    source: Source


class IssueOut(BaseModel):
    severity: Literal["blocking", "warning"]
    kind: Literal["ambiguous", "conflict", "missing", "unsupported", "other"]
    product_id: str | None
    text: str = Field(description="What is unclear or contradictory, and what a reviewer must decide")
    source: Source | None


class PolicyExtraction(BaseModel):
    products: list[ProductOut]
    issues: list[IssueOut]


POLICY_SYSTEM = f"""You turn a lender's policy or SOP document into a structured draft that a Virtual RM will
execute after a human reviews and approves it. Read the whole document, including tables and annexes.

For EVERY product or program in the document, extract:
- eligibility (age limits, minimum monthly income) as stated;
- applicant_fields: facts about the applicant that decide which documents apply (e.g. employment type, residential
  status, business constitution), each with snake_case option values;
- information: every item of information to collect from the applicant, as typed form fields, with conditions
  when it applies only to some applicants (e.g. employer name for salaried, business name for self-employed);
- documents: every document required, with conditions when it applies only to some applicants. A requirement stated
  for all programs (e.g. "PAN for every applicant") must be repeated in each product.

Rules:
- Cite a source for every item: the page number and a VERBATIM quote copied from that page. Never paraphrase quotes.
- Never invent a requirement, limit or format the document does not state. Use null when it is not stated.
- accepted_types must come only from: {', '.join(SUPPORTED_DOC_TYPES)}. If a document fits none of them (e.g. a
  cancelled cheque, a deed), list it with accepted_types = [] - do not force a wrong type.
- required_fields and verify_against must come only from: {', '.join(READABLE_FIELDS)}.
- Vague wording ("recent", "as applicable", "relevant documents", "etc.") -> still extract the item, and add an
  issue of kind "ambiguous" saying exactly what a reviewer must decide (e.g. how many months is "recent").
- Two places that disagree (e.g. a program section and an annex) -> an issue of kind "conflict" citing one of them in
  source and naming both values in the text. Ambiguities and conflicts that change who is eligible or what is
  collected are "blocking"; cosmetic ones are "warning".
- Requirements that apply after the documentation stage (e.g. before disbursal) -> do not add them as documents;
  add a "warning" issue of kind "other" noting they are out of scope.
- ids are snake_case and stable (pan, salary_slip, bank_statement, demat_statement ...)."""


# ---------------------------------------------------------------- PDF text
def page_texts(pdf: bytes) -> list[str]:
    from pypdf import PdfReader
    reader = PdfReader(io.BytesIO(pdf))
    return [(page.extract_text() or "") for page in reader.pages]


def _norm(text: str) -> str:
    text = text.lower().replace("’", "'").replace("‘", "'").replace("“", '"').replace("”", '"')
    text = re.sub(r"[‐-―]", "-", text)
    return re.sub(r"\s+", " ", text).strip()


def locate(pages: list[str], source: Source | dict | None) -> tuple[str, int | None]:
    """("ok"|"wrong_page"|"not_found"|"none", page where it was found)."""
    if not source:
        return "none", None
    page, quote = (source.page, source.quote) if isinstance(source, Source) else (source["page"], source["quote"])
    q = _norm(quote).strip(" .\"'")
    if not q:
        return "not_found", None
    if 1 <= page <= len(pages) and q in _norm(pages[page - 1]):
        return "ok", page
    found = next((i for i, t in enumerate(pages, 1) if q in _norm(t)), None)
    return ("wrong_page", found) if found else ("not_found", None)


# ---------------------------------------------------------------- issues
def _issue(severity: str, kind: str, product_id: str | None, text: str, source=None, origin: str = "check") -> dict:
    key = hashlib.sha1(f"{origin}|{kind}|{product_id}|{text}".encode()).hexdigest()[:12]
    src = source.model_dump() if isinstance(source, Source) else source
    return {"key": key, "severity": severity, "kind": kind, "product_id": product_id, "text": text,
            "source": src, "origin": origin}


def extraction_issues(ex: PolicyExtraction, pages: list[str]) -> list[dict]:
    """The model's own issues, plus traceability and executability checks on what it extracted."""
    issues = [_issue(i.severity, i.kind, i.product_id, i.text, i.source, origin="model") for i in ex.issues]
    seen_products = set()
    for p in ex.products:
        if p.id in seen_products:
            issues.append(_issue("blocking", "conflict", p.id, f"Product id {p.id} appears twice."))
        seen_products.add(p.id)
        items = [("product", p.name, p.source)] + \
                [("applicant question", f.id, f.source) for f in p.applicant_fields] + \
                [("information", f.label, f.source) for f in p.information] + \
                [("document", d.name, d.source) for d in p.documents]
        if p.eligibility.source:
            items.append(("eligibility", "eligibility", p.eligibility.source))
        for what, name, src in items:
            state, found = locate(pages, src)
            if state == "not_found":
                issues.append(_issue("blocking", "missing", p.id, f"The source quoted for {what} \"{name}\" is not in "
                                     f"the document (cited page {src.page}). Check it against the policy.", src))
            elif state == "wrong_page":
                issues.append(_issue("warning", "other", p.id, f"The source for {what} \"{name}\" is on page {found}, "
                                     f"not page {src.page} as cited.", src))
        for d in p.documents:
            if not [t for t in d.accepted_types if t in SUPPORTED_DOC_TYPES]:
                issues.append(_issue("blocking", "unsupported", p.id,
                                     f"\"{d.name}\" is not a document type the document reader can recognise "
                                     f"({', '.join(d.accepted_types) or 'none given'}). It is left out of the "
                                     "configuration: decide how it is collected (e.g. by the RM) or add the type.",
                                     d.source))
    return issues


def config_issues(cfg: ClientConfig) -> list[dict]:
    """Checks on the configuration as it will run - also re-run after the reviewer edits it."""
    issues = []
    for pid, p in cfg.products.items():
        e = p.eligibility
        if e.min_age is not None and e.max_age is not None and e.min_age > e.max_age:
            issues.append(_issue("blocking", "conflict", pid, f"Minimum age {e.min_age} is above maximum age {e.max_age}."))
        facts = {f.id: set(f.options) for f in p.applicant_fields}
        if not p.documents:
            issues.append(_issue("warning", "missing", pid, "No documents are required for this product."))
        ids = [d.id for d in p.documents]
        for dup in {i for i in ids if ids.count(i) > 1}:
            issues.append(_issue("blocking", "conflict", pid, f"Document id {dup} is used twice."))
        for d in p.documents:
            bad_types = [t for t in d.accepted_types if t not in SUPPORTED_DOC_TYPES]
            if bad_types or not d.accepted_types:
                issues.append(_issue("blocking", "unsupported", pid,
                                     f"{d.name}: unsupported document type(s) {', '.join(bad_types) or '(none)'}."))
            bad_fields = [f for f in d.required_fields if f not in READABLE_FIELDS]
            if bad_fields:
                issues.append(_issue("blocking", "unsupported", pid,
                                     f"{d.name}: the reader cannot extract {', '.join(bad_fields)}."))
            for field, wanted in d.when.items():
                values = wanted if isinstance(wanted, list) else [wanted]
                if field not in facts:
                    issues.append(_issue("blocking", "conflict", pid,
                                         f"{d.name} depends on {field}, which is never asked."))
                elif not set(values) <= facts[field]:
                    issues.append(_issue("blocking", "conflict", pid, f"{d.name} depends on {field} = "
                                         f"{', '.join(set(values) - facts[field])}, which is not one of its options."))
        for f in p.form_fields:
            for field, wanted in f.when.items():
                values = wanted if isinstance(wanted, list) else [wanted]
                if field not in facts:
                    issues.append(_issue("blocking", "conflict", pid,
                                         f"Form field {f.label} depends on {field}, which is never asked."))
                elif not set(values) <= facts[field]:
                    issues.append(_issue("blocking", "conflict", pid, f"Form field {f.label} depends on {field} = "
                                         f"{', '.join(set(values) - facts[field])}, which is not one of its options."))
            if f.pattern:
                try:
                    re.compile(f.pattern)
                except re.error:
                    issues.append(_issue("blocking", "other", pid, f"Form field {f.label}: the pattern is not valid."))
            if f.verify_against and f.verify_against not in READABLE_FIELDS:
                issues.append(_issue("blocking", "unsupported", pid,
                                     f"Form field {f.label} is checked against {f.verify_against}, which the reader "
                                     "cannot extract."))
    return issues


# ---------------------------------------------------------------- generating the configuration
def _product_config(p: ProductOut) -> dict:
    asked = {f.id for f in p.applicant_fields}
    elig = {k: v for k, v in p.eligibility.model_dump(exclude={"source"}).items() if v is not None}
    docs = []
    for d in p.documents:
        types = [t for t in d.accepted_types if t in SUPPORTED_DOC_TYPES]
        if not types:
            continue  # unsupported: reported as an issue, never silently forced into a wrong type
        doc = {"id": d.id, "name": d.name, "accepted_types": types,
               "required_fields": [f for f in d.required_fields if f in READABLE_FIELDS]}
        if d.months_required:
            doc["months_required"] = d.months_required
        if d.check_expiry:
            doc["check_expiry"] = True
        if d.conditions:
            doc["when"] = {c.field: c.values if len(c.values) > 1 else c.values[0] for c in d.conditions}
        docs.append(doc)
    fields = []
    for f in p.information:
        if f.id in asked:
            continue  # asked in chat as an applicant question, not on the form
        field = {"id": f.id, "label": f.label, "type": f.type}
        if not f.required:
            field["required"] = False
        for key in ("pattern", "min", "max", "verify_against"):
            value = getattr(f, key)
            if value is not None and (key != "verify_against" or value in READABLE_FIELDS):
                field[key] = value
        if f.options:
            field["options"] = f.options
        if f.conditions:
            field["when"] = {c.field: c.values if len(c.values) > 1 else c.values[0] for c in f.conditions}
        if f.id == "full_name":
            field["prefill"] = "full_name"
        fields.append(field)
    out = {"name": p.name, "description": p.description}
    if elig:
        out["eligibility"] = elig
    if p.applicant_fields:
        out["applicant_fields"] = [{"id": f.id, "question": f.question,
                                    "options": {o.value: o.label for o in f.options}} for f in p.applicant_fields]
    out["documents"] = docs
    if fields:
        out["form_fields"] = fields
    return out


def build_config_yaml(ex: PolicyExtraction, base: ClientConfig) -> str:
    """The tenant's current settings (client, consent, nudges, channels, CRM, destination) + the new products."""
    data = yaml.safe_load(base.source) if base.source else base.model_dump(exclude_none=True)
    data["products"] = {p.id: _product_config(p) for p in ex.products}
    return yaml.safe_dump(data, sort_keys=False, allow_unicode=True, width=110)


# ---------------------------------------------------------------- review, simulation, publication
def simulate(cfg: ClientConfig, limit: int = 12) -> list[dict]:
    """Sample applicants per product (every combination of applicant facts): what each would be asked for."""
    rows = []
    for pid, p in cfg.products.items():
        facts = [[(f.id, v, label) for v, label in f.options.items()] for f in p.applicant_fields]
        for combo in itertools.islice(itertools.product(*facts), limit):
            profile = {fid: v for fid, v, _ in combo}
            rows.append({"product": p.name, "product_id": pid,
                         "applicant": {fid: label for fid, _, label in combo} or {"(any applicant)": ""},
                         "documents": [d.name for d in p.documents_for(profile)],
                         "form": [f.label for f in p.form_fields_for(profile)]})
    return rows


def requirements_view(ex: PolicyExtraction, pages: list[str]) -> list[dict]:
    """Per product: the information and documents required, each with its source and whether it is traceable."""
    def src(s):
        if not s:
            return None
        state, found = locate(pages, s)
        return {"page": s.page, "quote": s.quote, "verified": state == "ok", "found_on": found}

    out = []
    for p in ex.products:
        facts = {f.id: {o.value: o.label for o in f.options} for f in p.applicant_fields}
        docs = []
        for d in p.documents:
            when = "; ".join(f"{c.field.replace('_', ' ')}: {', '.join(facts.get(c.field, {}).get(v, v) for v in c.values)}"
                             for c in d.conditions)
            docs.append({"id": d.id, "name": d.name, "applies": when or "everyone",
                         "accepted_types": d.accepted_types,
                         "included": any(t in SUPPORTED_DOC_TYPES for t in d.accepted_types),
                         "months_required": d.months_required, "source": src(d.source)})
        out.append({
            "id": p.id, "name": p.name, "description": p.description,
            "eligibility": p.eligibility.model_dump(exclude={"source"}) | {"source": src(p.eligibility.source)},
            "applicant_questions": [{"id": f.id, "question": f.question, "options": [o.label for o in f.options],
                                     "source": src(f.source)} for f in p.applicant_fields],
            "information": [{"id": f.id, "label": f.label, "type": f.type, "required": f.required,
                             "asked_in_chat": f.id in facts, "source": src(f.source)} for f in p.information],
            "documents": docs,
        })
    return out


def review(draft: dict) -> dict:
    """Everything a reviewer needs: requirements per product, issues (with resolutions), simulation, the config."""
    out = {k: draft[k] for k in ("id", "filename", "sha256", "status", "error", "uploaded_by", "approved_by",
                                 "approval_note", "published_version", "created_at", "updated_at", "edited")}
    out["pages"] = len(draft["pages"])
    out["source"] = "policy" if draft.get("extraction") else "console"
    if not draft.get("extraction") and not draft.get("config_yaml"):
        return out | {"issues": [], "products": [], "simulation": [], "config_yaml": None, "blocking_open": 0}
    ex = PolicyExtraction.model_validate(draft["extraction"]) if draft.get("extraction") else None
    issues = extraction_issues(ex, draft["pages"]) if ex else []
    simulation = []
    try:
        cfg = parse_config(draft["config_yaml"])
        issues += config_issues(cfg)
        simulation = simulate(cfg)
    except Exception as e:  # an edit that does not parse
        issues.append(_issue("blocking", "other", None, f"The configuration is not valid: {str(e)[:300]}"))
    resolutions = draft.get("resolutions") or {}
    for i in issues:
        i["resolution"] = resolutions.get(i["key"])
    open_blocking = [i for i in issues if i["severity"] == "blocking" and not i["resolution"]]
    return out | {"products": requirements_view(ex, draft["pages"]) if ex else [], "issues": issues,
                  "simulation": simulation,
                  "config_yaml": draft["config_yaml"], "blocking_open": len(open_blocking)}


def publish_yaml(draft: dict, approver: str, note: str, now: datetime) -> str:
    """The configuration exactly as it will run, with its provenance on top."""
    origin = (f"# Published from policy {draft['filename']} (sha256 {draft['sha256'][:16]})\n"
              if draft.get("extraction") else f"# Published from the console: {draft['filename']}\n")
    header = (origin +
              f"# Policy draft {draft['id']}, uploaded by {draft.get('uploaded_by') or 'unknown'}; "
              f"approved by {approver} on {now:%Y-%m-%d %H:%M %Z}\n"
              f"# Approval note: {note.strip() or '-'}\n"
              f"# Reviewer edited the generated configuration: {'yes' if draft.get('edited') else 'no'}\n")
    return header + draft["config_yaml"]


def save_published(yaml_text: str, version: str, out_dir: Path) -> Path:
    out_dir.mkdir(parents=True, exist_ok=True)
    path = out_dir / f"{version}.yaml"
    if not path.exists():  # immutable: a version is written once
        path.write_text(yaml_text, encoding="utf-8")
    return path
