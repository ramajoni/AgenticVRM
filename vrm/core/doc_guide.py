"""Answers to the questions customers ask around their documents, straight from the configuration.

"Why do you need my PAN?", "I don't have a salary slip", "which format?", "how recent should the statement be?",
"is my data safe?", "what is still pending?", "what happens next?" - these are answered from the product's own rules
(what each document must show, how many months, what else is accepted, a 'why' per document), so the answers are
right even when no AI model is available. guide() also goes into the AI's context, so its answers match.
Anything that is not clearly one of these questions goes to the AI (or to the RM). A customer who says they cannot
provide a document, with nothing else accepted in its place, is handed to the RM: only a person can make that call.
Asking whether something else will do ("is a passbook ok instead?") is a question, not that statement: it is answered
with what is accepted, and the RM is brought in only if the customer then says they cannot get the document.
"""
from __future__ import annotations

import re

WHY = {
    "pan_card": "PAN confirms your identity and tax status. It is required for KYC and for every loan in India.",
    "aadhaar": "Aadhaar confirms your identity and address for KYC.",
    "passport": "A passport confirms your identity (and address) for KYC.",
    "voter_id": "A voter ID confirms your identity and address for KYC.",
    "driving_licence": "A driving licence confirms your identity and address for KYC.",
    "salary_slip": "Your latest salary slip shows your employer and your monthly income, which the lender uses to "
                   "work out a loan amount you can comfortably repay.",
    "bank_statement": "Bank statements show your income credits and regular payments over recent months, so the "
                      "lender can see a steady repayment capacity.",
    "itr": "Your income tax return confirms your declared yearly income.",
    "gst_certificate": "The GST registration certificate confirms that your business is registered and active.",
}
KEYWORDS = {
    "pan_card": ["pan"], "aadhaar": ["aadhaar", "aadhar", "adhaar"], "passport": ["passport"],
    "voter_id": ["voter"], "driving_licence": ["driving", "licence", "license"],
    "salary_slip": ["salary slip", "payslip", "pay slip", "salary"], "bank_statement": ["bank statement", "statement"],
    "itr": ["itr", "income tax", "tax return"], "gst_certificate": ["gst"],
}
FORMATS = ("Send a clear photo or a PDF (JPEG, PNG or PDF, up to 10 MB) right here in this chat. Make sure all four "
           "corners are visible, with no glare or blur. A PDF downloaded from your bank or employer is best.")
NONE_OF = r"\bnone of (these|them|those)\b|\bneither\b|\bi have none\b"
INTENTS = [  # checked in order; the first that matches wins
    # "I don't have it": a statement, which brings in the RM when nothing else is accepted
    ("missing", r"\b(don'?t|do not|didn'?t|dont|no longer|can'?t|cannot) (have|get|find)\b|\blost\b|\bnot available\b|"
                + NONE_OF),
    # "Will something else do?": a question, answered with what is accepted
    ("instead", r"\balternatives?\b|\binstead\b|\bother (document|proof)s?\b|\bsubstitute\b|\bin place of\b|"
                r"\brather than\b"),
    ("safe", r"\b(safe|secure|security|privacy|private|misuse|share my data|who can see)\b"),
    ("format", r"\b(format|pdf|jpe?g|png|file size|size limit|scanned copy|photo (is )?(ok|okay|fine|enough)|"
               r"how (do|can|should) i (send|share|upload)|can i (send|share|upload))\b"),
    ("recent", r"\b(how (recent|old)|how many months|which months?|last \d+ months?)\b"),
    ("show", r"\b(what (should|must|does) (it|the \w+( \w+)?) (show|have|contain)|which details|details (needed|required))\b"),
    ("why", r"\b(why|what for|purpose|reason)\b|\b(is|are) (it|this|these|they) (really )?(needed|required|necessary|mandatory)\b"),
    ("pending", r"\b(what('?s| is)? (pending|left|remaining|still needed)|still (need|pending|required)|status)\b"),
    ("next", r"\b(what (happens )?next|next steps?|how long (will|does|would|till|until)|when will (i|it|my|the)|"
             r"approv|disburs)"),
]
WHY_ASKED = dict(INTENTS)["why"]
WANTS_PERSON = r"\b(talk|speak) to\b|\bcall me\b|\bhuman\b|\breal person\b|\bmanager\b|\bcomplain"
DOC_WORDS = r"\b(documents?|proofs?|papers|these)\b"


def _docs(product, profile: dict) -> list:
    return product.documents_for(profile) if product else []


def short(name: str) -> str:
    """'Bank statement, last 3 months' -> 'bank statement'; 'PAN card' stays; 'Latest salary slip' -> 'salary slip'."""
    s = re.sub(r"^latest\s+", "", name.split(",")[0].strip(), flags=re.I)
    return s[0].lower() + s[1:] if len(s) > 1 and s[1].islower() else s


def _mentioned(text: str, docs: list):
    low = text.lower()
    for d in docs:
        if d.name.lower() in low or short(d.name).lower() in low:
            return d
    for d in docs:
        for t in d.accepted_types:
            if any(re.search(rf"\b{re.escape(k)}\b", low) for k in KEYWORDS.get(t, [])):
                return d
    return None


def _why(d) -> str:
    return d.why or next((WHY[t] for t in d.accepted_types if t in WHY),
                         f"The {short(d.name)} is one of the documents this loan needs, under the lender's policy.")


def _shows(d) -> str:
    parts = []
    if d.required_fields:
        fields = [f.replace("_", " ") for f in d.required_fields]
        parts.append("it must clearly show your " + (fields[0] if len(fields) == 1
                                                     else ", ".join(fields[:-1]) + " and " + fields[-1]))
    if d.months_required:
        parts.append(f"it must cover the last {d.months_required} months")
    if d.check_expiry:
        parts.append("it must not be expired")
    return (f"For the {short(d.name)}, " + "; ".join(parts) + ".") if parts else f"Any clear copy of your {short(d.name)} works."


def _accepted(d, rm: str) -> str | None:
    """What else is accepted for this document, from the configuration; None if only the document itself."""
    accepted = [t.replace("_", " ") for t in d.accepted_types]
    alt = d.alternatives or (f"For the {short(d.name)} I can accept any of these: {', '.join(accepted)}."
                             if len(accepted) > 1 else None)
    return f"{alt} If you have none of these, tell me and I'll bring in {rm}." if alt else None


def guide(product, profile: dict) -> list[dict]:
    """The document guide for the AI's context: why, what it must show, what else is accepted."""
    return [{"document": d.name, "why": _why(d), "must_show": _shows(d),
             "accepted": [t.replace("_", " ") for t in d.accepted_types], "alternatives": d.alternatives}
            for d in _docs(product, profile)]


def answer(engine, case, text: str) -> tuple[str, str | None] | None:
    """(a ready answer, a reason to bring in the RM or None) for a document question, or None when it is not clearly
    one (the AI or the RM takes it)."""
    product = engine.product(case)
    low = text.lower()
    if not product or len(text) > 400 or re.search(WANTS_PERSON, low):
        return None
    intent = next((name for name, pattern in INTENTS if re.search(pattern, low)), None)
    if not intent:
        return None
    docs = _docs(product, case.profile)
    doc = _mentioned(text, docs)
    client, rm = engine.cfg.client.name, engine.cfg.client.rm_name
    if intent == "why":
        if doc:
            return _why(doc), None
        if not docs or not re.search(DOC_WORDS, low):
            return None
        return "Each document backs up one part of your application:\n" + \
            "\n".join(f"- {d.name}: {_why(d)}" for d in docs[:4]), None
    if intent == "missing":
        if not doc:
            if re.search(NONE_OF, low):
                return (f"Thanks for telling me. I've asked {rm} to look at other options with you.",
                        f'Customer says they cannot provide the documents asked for: "{text.strip()[:160]}"')
            return None
        alt = _accepted(doc, rm)
        if alt:
            return alt, None
        return (f"The {short(doc.name)} is needed for this loan, and I can't change that myself. I've asked {rm} to "
                "look at other options with you.",
                f"Customer says they cannot provide the {short(doc.name)}: \"{text.strip()[:160]}\"")
    if intent == "instead":
        if not doc:
            return None  # the AI answers it, with the guide (what each document accepts) in its context
        months = f", covering the last {doc.months_required} months" if doc.months_required else ""
        reply = _accepted(doc, rm) or (
            f"For this loan I can only accept the {short(doc.name)} itself{months}; nothing else can take its place. "
            f"If you can't get it, tell me and I'll bring in {rm} to look at other options.")
        return (f"{_why(doc)} {reply}" if re.search(WHY_ASKED, low) else reply), None
    if intent == "format":
        return FORMATS, None
    if intent == "recent":
        target = doc or (next((d for d in docs if d.months_required), None) if re.search(DOC_WORDS, low) else None)
        if not target:
            return None
        if target.months_required:
            return f"The {short(target.name)} must cover the last {target.months_required} months, up to this month.", None
        return f"Please send your latest {short(target.name)}.", None
    if intent == "show":
        return (_shows(doc), None) if doc else None
    if intent == "safe":
        return (f"Your documents go only to {client}, through this secure chat, and are used only for this "
                "application. I will never ask for OTPs, passwords, PINs or card details - please don't share them."), None
    if intent == "pending":
        return engine._checklist_text(case.customer_id), None
    if intent == "next":
        return (f"Once everything is in, {client}'s team reviews your application and {rm} will update you on the "
                "next steps. I can't promise a decision or a timeline."), None
    return None
