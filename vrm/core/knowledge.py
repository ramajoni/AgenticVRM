"""Product & service knowledge base the conversational bot answers from.

Layout (one folder per product id, plus _common for things that apply to all):
    config/knowledge/_common/*.md|.txt|.pdf
    config/knowledge/personal_loan/*.md|.txt|.pdf
The client drops brochures, fee schedules, FAQs and T&Cs here. Text is extracted once at
startup and given to the Virtual RM agent in its instructions (prompt-cached), so repeat questions are cheap.
"""
from __future__ import annotations

import logging
from pathlib import Path

log = logging.getLogger(__name__)
MAX_CHARS_PER_PRODUCT = 400_000  # ~100k tokens; beyond this, switch to retrieval


class KnowledgeBase:
    def __init__(self, root: str | Path | None):
        self.docs: dict[str, list[tuple[str, str]]] = {}  # folder -> [(filename, text)]
        if root and Path(root).is_dir():
            for folder in sorted(p for p in Path(root).iterdir() if p.is_dir()):
                self.docs[folder.name] = [(f.name, t) for f in sorted(folder.iterdir())
                                          if (t := _read(f))]
        log.info("knowledge base: %s", {k: len(v) for k, v in self.docs.items()})

    def for_product(self, product_id: str | None) -> str:
        """All text relevant to a product (common + product). No product: common + every product."""
        folders = ["_common"] + ([product_id] if product_id else [k for k in self.docs if k != "_common"])
        parts = []
        for folder in folders:
            for name, text in self.docs.get(folder, []):
                parts.append(f'<document source="{folder}/{name}">\n{text.strip()}\n</document>')
        joined = "\n\n".join(parts)
        if len(joined) > MAX_CHARS_PER_PRODUCT:
            log.warning("knowledge for %s is %d chars; truncating - use retrieval at this size",
                        product_id, len(joined))
            joined = joined[:MAX_CHARS_PER_PRODUCT]
        return joined


def _read(path: Path) -> str:
    try:
        if path.suffix.lower() in (".md", ".txt"):
            return path.read_text(encoding="utf-8")
        if path.suffix.lower() == ".pdf":
            from pypdf import PdfReader
            return "\n".join(page.extract_text() or "" for page in PdfReader(str(path)).pages)
    except Exception:
        log.exception("could not read %s", path)
    return ""
