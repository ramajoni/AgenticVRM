"""Write a synthetic multi-product documentation SOP as a PDF, for testing policy-to-configuration construction.

    python scripts/make_sample_policy.py            -> config/policies/sample_lending_programs.pdf

SAMPLE CONTENT ONLY - not SBI Securities policy. It deliberately contains things construction must catch:
a vague "recent" requirement, an age limit that differs between the body and the annex, and documents the
document reader cannot classify yet.
"""
from __future__ import annotations

from pathlib import Path

PAGES = [
    ["SAMPLE LENDING PROGRAMS - DOCUMENTATION SOP (SYNTHETIC)",
     "Version 0.3 - prepared for the Virtual RM proof of concept. Not SBI Securities policy.",
     "",
     "1. Scope",
     "This SOP lists, for each program, who may apply, the information to collect from the applicant",
     "and the documents required before a case is sent to the credit team.",
     "",
     "2. Programs covered",
     "2.1 Sample Personal Loan (PL)",
     "2.2 Loan Against Securities (LAS)",
     "2.3 Sample Business Loan (BL)",
     "",
     "3. Rules for all programs",
     "3.1 A PAN card is mandatory for every applicant.",
     "3.2 Names on all documents must match the PAN card.",
     "3.3 Identity and address documents must be valid on the date of submission (not expired).",
     "3.4 The applicant must give consent before any details or documents are collected."],
    ["4. Sample Personal Loan (PL)",
     "4.1 Eligibility: applicants aged 21 to 60 years with a net monthly income of at least Rs 25,000.",
     "4.2 Information to collect: full name as on PAN, date of birth, PAN, email address, mobile number,",
     "employment type (salaried or self-employed), loan amount between Rs 50,000 and Rs 15,00,000,",
     "and tenure of 12, 24, 36 or 48 months.",
     "4.3 Documents for salaried applicants: the latest salary slip and bank statements for the last",
     "3 months.",
     "4.4 Documents for self-employed applicants: the income tax return (ITR) for the latest year and",
     "the GST registration certificate.",
     "4.5 The net monthly income declared in the application must match the salary slip within 20 percent."],
    ["5. Loan Against Securities (LAS)",
     "5.1 Eligibility: applicants aged 18 to 70 years. No minimum income applies.",
     "5.2 Information to collect: full name as on PAN, date of birth, PAN, email address, residential",
     "status (resident Indian or NRI), demat account number, depository (NSDL or CDSL), and loan",
     "amount between Rs 1,00,000 and Rs 2,00,00,000.",
     "5.3 Documents for all LAS applicants: PAN card, address proof (Aadhaar, passport, voter ID or",
     "driving licence) and a recent demat holding statement.",
     "5.4 Documents for NRI applicants: passport and overseas address proof, in addition to 5.3.",
     "5.5 A cancelled cheque for the repayment account is required before disbursal."],
    ["6. Sample Business Loan (BL)",
     "6.1 Eligibility: applicants aged 25 to 65 years whose business has operated for at least 3 years.",
     "6.2 Information to collect: applicant name, PAN, business name, GST number, business",
     "constitution (proprietorship, partnership or company), annual turnover, and loan amount.",
     "6.3 Documents for all BL applicants: PAN card, GST registration certificate, income tax returns",
     "for the last 2 years and bank statements for the last 6 months.",
     "6.4 Documents for partnerships: the partnership deed.",
     "6.5 Documents for companies: the certificate of incorporation.",
     "6.6 The business name on the GST certificate must match the business name declared."],
    ["Annex A - Document matrix (summary)",
     "Program | Min age | Max age | Identity | Income / business evidence",
     "PL      | 21      | 60      | PAN      | Salaried: salary slip, 3 months bank statement; Self-employed: ITR, GST",
     "LAS     | 18      | 70      | PAN, address proof | Demat holding statement",
     "BL      | 21      | 65      | PAN      | GST certificate, ITR (2 years), 6 months bank statement",
     "",
     "Where this annex and the program sections differ, contact the policy owner.",
     "",
     "END OF SAMPLE SOP"],
]


def _escape(text: str) -> str:
    return text.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")


def build_pdf(pages: list[list[str]]) -> bytes:
    """A small, valid PDF: one Helvetica text stream per page, so text extraction keeps every line."""
    objects: list[str] = []
    n_pages = len(pages)
    page_ids = [3 + 2 * i for i in range(n_pages)]
    font_id = 3 + 2 * n_pages
    objects.append("<< /Type /Catalog /Pages 2 0 R >>")
    objects.append(f"<< /Type /Pages /Kids [{' '.join(f'{p} 0 R' for p in page_ids)}] /Count {n_pages} >>")
    for i, lines in enumerate(pages):
        body = ["BT", "/F1 10 Tf", "13 TL", "50 790 Td"]
        for j, line in enumerate(lines):
            size = 13 if j == 0 else 10
            body += [f"/F1 {size} Tf", f"({_escape(line)}) Tj", "T*"]
        body += ["/F1 8 Tf", "T*", f"(Page {i + 1} of {n_pages} - synthetic sample, not SBI policy) Tj", "ET"]
        stream = "\n".join(body)
        objects.append(f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 595 842] /Contents {page_ids[i] + 1} 0 R "
                       f"/Resources << /Font << /F1 {font_id} 0 R >> >> >>")
        objects.append(f"<< /Length {len(stream.encode('latin-1'))} >>\nstream\n{stream}\nendstream")
    objects.append("<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica /Encoding /WinAnsiEncoding >>")
    out = b"%PDF-1.4\n"
    offsets = []
    for i, obj in enumerate(objects, 1):
        offsets.append(len(out))
        out += f"{i} 0 obj\n{obj}\nendobj\n".encode("latin-1")
    xref = len(out)
    out += f"xref\n0 {len(objects) + 1}\n0000000000 65535 f \n".encode()
    out += b"".join(f"{o:010d} 00000 n \n".encode() for o in offsets)
    out += f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode()
    return out


if __name__ == "__main__":
    target = Path(__file__).resolve().parent.parent / "config" / "policies" / "sample_lending_programs.pdf"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(build_pdf(PAGES))
    print(f"wrote {target} ({target.stat().st_size} bytes, {len(PAGES)} pages)")
