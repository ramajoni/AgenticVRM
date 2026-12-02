"""Dynamic application forms, generated from the product config and rendered with A2UI v1.0.

The client admin lists `form_fields` per product in the config; this module turns them into
A2UI agent-to-renderer messages (createSurface / updateDataModel / deleteSurface) using the
basic catalog, and validates the renderer's `action` event on the server, so a client-side
check can never be skipped.

Spec: https://github.com/a2ui-project/a2ui (specification/v1_0, catalogs/basic/v1)
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import re
import time
from datetime import date

from vrm.core.config import FormField, Product

VERSION = "1.0"
BASIC_CATALOG = "https://a2ui.org/specification/v1_0/catalogs/basic/catalog.json"
SURFACE = "application_form"
SUBMIT_ACTION = "submit_application"

PHONE_RE = r"^[6-9][0-9]{9}$"
EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


# ---------------------------------------------------------------- signed links
def make_token(secret: str, customer_id: str, ttl_seconds: int = 7 * 86400) -> str:
    payload = json.dumps({"c": customer_id, "e": int(time.time()) + ttl_seconds}, separators=(",", ":")).encode()
    sig = hmac.new(secret.encode(), payload, hashlib.sha256).digest()[:16]
    return _b64(payload) + "." + _b64(sig)


def read_token(secret: str, token: str) -> str | None:
    """Returns the customer id, or None if the token is forged or expired."""
    try:
        p, s = token.split(".")
        payload = _unb64(p)
        if not hmac.compare_digest(_unb64(s), hmac.new(secret.encode(), payload, hashlib.sha256).digest()[:16]):
            return None
        data = json.loads(payload)
        return data["c"] if data["e"] > time.time() else None
    except (ValueError, KeyError):
        return None


def _b64(b: bytes) -> str:
    return base64.urlsafe_b64encode(b).rstrip(b"=").decode()


def _unb64(s: str) -> bytes:
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


# ---------------------------------------------------------------- A2UI messages
def _path(field_id: str) -> dict:
    return {"@path": f"/form/{field_id}"}


def _checks(f: FormField) -> list[dict]:
    value = _path(f.id)
    checks: list[dict] = []
    if f.type == "consent":
        if f.required:
            checks.append({"condition": value, "message": "Please tick this box to continue."})
        return checks
    if f.required:
        checks.append({"condition": {"@call": "required", "args": {"value": value}},
                       "message": f"{f.label} is required."})
    if f.pattern:
        checks.append({"condition": {"@call": "regex", "args": {"value": value, "pattern": f.pattern}},
                       "message": f.pattern_message or f"{f.label} is not in the right format."})
    if f.type == "email":
        checks.append({"condition": {"@call": "email", "args": {"value": value}},
                       "message": "Enter a valid email address."})
    if f.type == "phone":
        checks.append({"condition": {"@call": "regex", "args": {"value": value, "pattern": PHONE_RE}},
                       "message": "Enter a 10-digit mobile number."})
    if f.type == "number" and (f.min is not None or f.max is not None):
        args = {"value": value} | ({"min": f.min} if f.min is not None else {}) | (
            {"max": f.max} if f.max is not None else {})
        checks.append({"condition": {"@call": "numeric", "args": args}, "message": _range_msg(f)})
    return checks


def _range_msg(f: FormField) -> str:
    if f.min is not None and f.max is not None:
        return f"Enter a number between {f.min:,.0f} and {f.max:,.0f}."
    return f"Enter at least {f.min:,.0f}." if f.min is not None else f"Enter at most {f.max:,.0f}."


def _field_component(f: FormField) -> dict:
    base = {"id": f"field_{f.id}"}
    checks = _checks(f)
    if checks:
        base["@checks"] = checks
    if f.type == "date":
        return base | {"component": "DateTimeInput", "label": f.label, "value": _path(f.id), "enableDate": True}
    if f.type == "choice":
        return base | {"component": "ChoicePicker", "label": f.label, "value": _path(f.id),
                       "variant": "mutuallyExclusive", "displayStyle": "chips",
                       "options": [{"label": o, "value": o} for o in f.options]}
    if f.type == "consent":
        return base | {"component": "CheckBox", "label": f.label, "value": _path(f.id)}
    variant = {"number": "number", "long_text": "longText"}.get(f.type, "shortText")
    comp = base | {"component": "TextField", "label": f.label, "value": _path(f.id), "variant": variant}
    if f.placeholder:
        comp["placeholder"] = f.placeholder
    return comp


def initial_value(f: FormField, prefill: dict):
    if f.type == "choice":
        return [prefill[f.id]] if prefill.get(f.id) else []
    if f.type == "consent":
        return bool(prefill.get(f.id, False))
    v = prefill.get(f.id)
    return "" if v is None else str(v)


def form_messages(product: Product, client_name: str, prefill: dict,
                  fields: list[FormField] | None = None) -> list[dict]:
    """The agent-to-renderer messages that draw the application form: `fields` are the ones this applicant
    still has to fill in (default: all of the product's)."""
    fields = product.form_fields if fields is None else fields
    components: list[dict] = [
        {"id": "title", "component": "Text", "text": f"## {product.name} application"},
        {"id": "intro", "component": "Text", "variant": "caption",
         "text": f"{client_name} - takes about 2 minutes. Your documents are collected separately in chat."},
        {"id": "status", "component": "Text", "variant": "caption", "text": {"@path": "/status"}},
    ]
    body_ids = []
    for f in fields:
        comp = _field_component(f)
        err = {"id": f"error_{f.id}", "component": "Text", "variant": "caption",
               "text": {"@path": f"/errors/{f.id}"}}
        components += [comp, err]
        body_ids += [comp["id"], err["id"]]
    components += [
        {"id": "fields", "component": "Column", "children": body_ids},
        {"id": "card", "component": "Card", "child": "fields"},
        {"id": "submit_label", "component": "Text", "text": "Submit"},
        {"id": "submit", "component": "Button", "variant": "primary", "child": "submit_label",
         "action": {"event": {"name": SUBMIT_ACTION,
                              "context": {f.id: _path(f.id) for f in fields}}}},
        {"id": "root", "component": "Column", "children": ["title", "intro", "status", "card", "submit"]},
    ]
    data_model = {"form": {f.id: initial_value(f, prefill) for f in fields},
                  "errors": {f.id: "" for f in fields}, "status": ""}
    return [{"version": VERSION, "createSurface": {
        "surfaceId": SURFACE, "catalogId": BASIC_CATALOG, "components": components, "dataModel": data_model}}]


def error_messages(errors: dict[str, str], fields: list[FormField]) -> list[dict]:
    return [
        {"version": VERSION, "updateDataModel": {"surfaceId": SURFACE, "path": "/errors",
                                                 "value": {f.id: errors.get(f.id, "") for f in fields}}},
        {"version": VERSION, "updateDataModel": {"surfaceId": SURFACE, "path": "/status",
                                                 "value": "Please correct the highlighted fields."}},
    ]


def done_messages(text: str) -> list[dict]:
    return [
        {"version": VERSION, "deleteSurface": {"surfaceId": SURFACE}},
        {"version": VERSION, "createSurface": {"surfaceId": "form_done", "catalogId": BASIC_CATALOG, "components": [
            {"id": "done_title", "component": "Text", "text": "## Thank you"},
            {"id": "done_text", "component": "Text", "text": text},
            {"id": "root", "component": "Column", "children": ["done_title", "done_text"]},
        ]}},
    ]


def error_envelope(code: str, message: str, surface_id: str = SURFACE) -> dict:
    return {"version": VERSION, "error": {"code": code, "message": message, "surfaceId": surface_id}}


# ---------------------------------------------------------------- server-side validation
def validate_submission(product: Product, context: dict, today: date,
                        fields: list[FormField] | None = None) -> tuple[dict, dict[str, str]]:
    """Re-checks every rule the renderer checked. Returns (clean values, errors by field id)."""
    clean, errors = {}, {}
    for f in product.form_fields if fields is None else fields:
        raw = context.get(f.id)
        if f.type == "choice":
            raw = raw[0] if isinstance(raw, list) and raw else (raw if isinstance(raw, str) else "")
        value, error = check_value(f, raw, today)
        if error:
            errors[f.id] = error
        elif value is not None or f.type == "consent":
            clean[f.id] = value
    return clean, errors


def check_value(f: FormField, raw, today: date) -> tuple[object, str | None]:
    """One field's value, cleaned, or an error. The form page and the questions asked in chat both use it."""
    if f.type == "consent":
        if f.required and raw is not True:
            return None, "Please tick this box to continue."
        return raw is True, None
    value = str(raw).strip() if raw is not None else ""
    if not value:
        return None, (f"{f.label} is required." if f.required else None)
    if f.type in ("text", "long_text") and f.pattern:
        if "a-z" not in f.pattern:  # pattern only allows capitals: accept lower-case input
            value = value.upper()
        if not re.fullmatch(f.pattern, value):
            return None, f.pattern_message or f"{f.label} is not in the right format."
    if f.type == "email" and not EMAIL_RE.match(value):
        return None, "Enter a valid email address."
    if f.type == "phone":
        value = re.sub(r"[\s-]", "", value).removeprefix("+91")
        if not re.fullmatch(PHONE_RE, value):
            return None, "Enter a 10-digit mobile number."
    if f.type == "number":
        try:
            num = float(value.replace(",", ""))
        except ValueError:
            return None, "Enter a number."
        if (f.min is not None and num < f.min) or (f.max is not None and num > f.max):
            return None, _range_msg(f)
        return num, None
    if f.type == "date":
        try:
            d = date.fromisoformat(value[:10])
        except ValueError:
            return None, "Enter a valid date, for example 12-04-1990."
        if d >= today:
            return None, "Date must be in the past."
        return d.isoformat(), None
    if f.type == "choice" and f.options and value not in f.options:
        return None, "Choose one of the options."
    return value, None


# ---------------------------------------------------------------- the same fields, asked in chat
YES = {"yes", "y", "yes please", "i confirm", "confirm", "confirmed", "i agree", "agree", "ok", "okay", "sure"}
SKIP = {"skip", "skip it", "skip this", "na", "n/a", "none", "not applicable", "no"}
_MONTHS = {m: i for i, m in enumerate(["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov",
                                       "dec"], 1)}
_UNITS = {"lakh": 1e5, "lakhs": 1e5, "lac": 1e5, "lacs": 1e5, "l": 1e5, "crore": 1e7, "crores": 1e7, "cr": 1e7,
          "k": 1e3, "thousand": 1e3}


def question_for(f: FormField) -> str:
    if f.question:
        return f.question
    if f.type == "consent":
        return f"Please confirm: {f.label}."
    hint = {"date": " (for example 12-04-1990)", "phone": " (10-digit mobile)"}.get(f.type, "")
    if f.placeholder:
        hint = f" (for example {f.placeholder})"
    elif f.type == "number" and (f.min is not None or f.max is not None):
        hint = f" ({_range_msg(f)[6:].rstrip('.')})"  # "between 50,000 and 1,500,000"
    return f"Please share your {f.label[:1].lower() + f.label[1:]}{hint}."


def chat_options(f: FormField) -> list[tuple[str, str]]:
    """Answer buttons for a question asked in chat."""
    opts = [(o, o) for o in f.options] if f.type == "choice" else [("I confirm", "yes")] if f.type == "consent" else []
    return opts + ([] if f.required else [("Skip", "skip")])


def parse_chat_answer(f: FormField, text: str, today: date) -> tuple[object, str | None]:
    """A typed or spoken answer to one question, normalized ("5 lakh", "12/04/1990", "24 months") and then checked
    exactly like the form page."""
    t = " ".join(str(text).split())
    low = t.lower().rstrip(".!")
    if not f.required and low in SKIP:
        return None, None
    if f.type == "consent":
        return check_value(f, low in YES, today) if low in YES else (None, "Please reply \"I confirm\" to continue.")
    if f.type == "choice":
        pick = next((o for o in f.options if o.lower() == low), None) or next(
            (o for o in f.options if re.match(rf"{re.escape(o.lower())}\b", low)), None)
        return check_value(f, pick or t, today)
    if f.type == "number":
        n = _number(low)
        return check_value(f, n if n is not None else t, today)
    if f.type == "date":
        d = _date(low)
        return check_value(f, d.isoformat() if d else t, today)
    return check_value(f, t, today)


def _number(low: str) -> float | None:
    s = re.sub(r"(rs\.?|inr|₹|/-)", "", low).replace(",", "").strip()
    m = re.fullmatch(r"(\d+(?:\.\d+)?)\s*([a-z]+)?", s)
    if not m or (m.group(2) and m.group(2) not in _UNITS):
        return None
    return float(m.group(1)) * _UNITS.get(m.group(2) or "", 1)


def _date(low: str) -> date | None:
    try:
        if m := re.fullmatch(r"(\d{4})-(\d{1,2})-(\d{1,2})", low):
            return date(int(m[1]), int(m[2]), int(m[3]))
        if m := re.fullmatch(r"(\d{1,2})[-/. ](\d{1,2})[-/. ](\d{4})", low):
            return date(int(m[3]), int(m[2]), int(m[1]))  # day first, as written in India
        if m := re.fullmatch(r"(\d{1,2})(?:st|nd|rd|th)? ([a-z]+),? (\d{4})", low):
            return date(int(m[3]), _MONTHS[m[2][:3]], int(m[1]))
        if m := re.fullmatch(r"([a-z]+) (\d{1,2})(?:st|nd|rd|th)?,? (\d{4})", low):
            return date(int(m[3]), _MONTHS[m[1][:3]], int(m[2]))
    except (KeyError, ValueError):
        return None
    return None
