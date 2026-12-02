"""Deterministic validation rules driven by the client config.

Outcomes per uploaded document:
  accepted - meets the requirement
  partial  - valid but incomplete (e.g. 4 of 6 statement months); ask for the rest
  rejected - customer can fix it (wrong document, unreadable, expired, field missing)
  flagged  - received, but needs a human (name mismatch); does not block collection
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import date
from difflib import SequenceMatcher

from vrm.core.config import DocumentRequirement, Eligibility
from vrm.core.llm import ExtractedDocument

PAN_RE = re.compile(r"^[A-Z]{5}[0-9]{4}[A-Z]$")
GST_RE = re.compile(r"^[0-9]{2}[A-Z]{5}[0-9]{4}[A-Z][0-9A-Z]Z[0-9A-Z]$")

FIELD_LABELS = {
    "full_name": "name", "pan_number": "PAN number", "date_of_birth": "date of birth",
    "address": "address", "employer_name": "employer name", "net_monthly_income": "net salary",
    "business_name": "business name", "gst_number": "GST number",
}


@dataclass
class Result:
    status: str
    customer_reasons: list[str] = field(default_factory=list)  # safe to show the customer
    rm_reasons: list[str] = field(default_factory=list)        # for the RM only
    months_collected: list[str] = field(default_factory=list)


def normalise_name(name: str) -> str:
    name = re.sub(r"\b(mr|mrs|ms|dr|shri|smt)\.?\s+", "", name.lower())
    return " ".join(re.sub(r"[^a-z ]", " ", name).split())


def name_similarity(a: str, b: str) -> float:
    a, b = normalise_name(a), normalise_name(b)
    if not a or not b:
        return 0.0
    # Tolerate initials and middle names: compare sorted tokens too, take the best.
    direct = SequenceMatcher(None, a, b).ratio()
    tokens = SequenceMatcher(None, " ".join(sorted(a.split())), " ".join(sorted(b.split()))).ratio()
    subset = 1.0 if set(a.split()) <= set(b.split()) or set(b.split()) <= set(a.split()) else 0.0
    return max(direct, tokens, subset * 0.9)


def match_requirement(doc_type: str, pending: list[DocumentRequirement]) -> DocumentRequirement | None:
    return next((r for r in pending if doc_type in r.accepted_types), None)


def validate(doc: ExtractedDocument, req: DocumentRequirement, *, declared_name: str | None,
             other_names: list[str], months_so_far: list[str], name_threshold: float,
             today: date) -> Result:
    if not doc.readable:
        issues = doc.quality_issues or ["the image is not clear enough to read"]
        return Result("rejected", [f"I couldn't read it clearly: {'; '.join(issues)}. Please send a sharper photo."])

    missing = [f for f in req.required_fields if getattr(doc, f, None) in (None, "", [])]
    if missing:
        labels = ", ".join(FIELD_LABELS.get(f, f) for f in missing)
        return Result("rejected", [f"I couldn't find the {labels} on it. Please send the full page or the other side."])

    if doc.pan_number and not PAN_RE.match(doc.pan_number.replace(" ", "").upper()):
        return Result("rejected", ["The PAN number doesn't look right. Please send a clearer photo of the PAN card."])

    if doc.gst_number and not GST_RE.match(doc.gst_number.replace(" ", "").upper()):
        return Result("rejected", ["The GST number doesn't look right. Please send the GST certificate again."])

    if req.check_expiry and doc.expiry_date:
        try:
            if date.fromisoformat(doc.expiry_date) < today:
                return Result("rejected", [f"This document expired on {doc.expiry_date}. Please send a valid one."])
        except ValueError:
            pass

    result = Result("accepted")

    if req.months_required:
        months = sorted(set(months_so_far) | set(doc.statement_months))
        result.months_collected = months
        n = req.months_required
        # Tolerate a statement that ends mid-month: any n months from the last n+1 plus this month count.
        window = set(_recent_months(today, n + 1)) | {f"{today.year:04d}-{today.month:02d}"}
        covered = [m for m in months if m in window]
        missing_months = [] if len(covered) >= n else [m for m in _recent_months(today, n) if m not in months]
        if missing_months:
            result.status = "partial"
            result.customer_reasons.append(
                f"Thanks. I still need the statement for {', '.join(_pretty(m) for m in missing_months)} "
                f"(we need the last {req.months_required} months).")

    if declared_name and doc.full_name:
        candidates = [declared_name, *other_names]
        best = max(name_similarity(doc.full_name, n) for n in candidates)
        if best < name_threshold:
            result.rm_reasons.append(
                f"Name on {req.name} is '{doc.full_name}', declared name is '{declared_name}' "
                f"(similarity {best:.2f}).")
            if result.status == "accepted":
                result.status = "flagged"

    return result


def check_eligibility(rules: Eligibility, *, dob: str | None, monthly_income: float | None,
                      today: date) -> list[str]:
    """Returns reasons for the RM. Never shown to the customer as a rejection."""
    issues = []
    if dob and (rules.min_age or rules.max_age):
        try:
            b = date.fromisoformat(dob)
            age = today.year - b.year - ((today.month, today.day) < (b.month, b.day))
            if rules.min_age and age < rules.min_age:
                issues.append(f"Age {age} is below the minimum of {rules.min_age}.")
            if rules.max_age and age > rules.max_age:
                issues.append(f"Age {age} is above the maximum of {rules.max_age}.")
        except ValueError:
            issues.append(f"Date of birth '{dob}' could not be read.")
    if rules.min_monthly_income and monthly_income is not None and monthly_income < rules.min_monthly_income:
        issues.append(f"Net monthly income Rs {monthly_income:,.0f} is below the minimum of "
                      f"Rs {rules.min_monthly_income:,.0f}.")
    return issues


def _recent_months(today: date, n: int) -> list[str]:
    """The n full calendar months before the current one, as YYYY-MM."""
    y, m = today.year, today.month
    out = []
    for _ in range(n):
        m -= 1
        if m == 0:
            y, m = y - 1, 12
        out.append(f"{y:04d}-{m:02d}")
    return list(reversed(out))


def _pretty(ym: str) -> str:
    y, m = ym.split("-")
    return date(int(y), int(m), 1).strftime("%b %Y")
