"""The AI layer, built on the OpenAI Agents SDK: one agent per job, each with strict structured output.

  Document reader   extract_document  classify an uploaded document and read its printed values
  Virtual RM        converse          answer the customer from the product knowledge and the case
  Reminder writer   nudge             a short follow-up for a customer who went quiet
  Channel writer    adapt             the same message, shaped for the channel it goes on
  Channel picker    pick_channel      where a reminder or RM message should go
  Policy reader     extract_policy    a lending-policy PDF -> a draft configuration (vrm/builder)

Voice is not here: phone calls (Sarvam voice agent) and speech in the chat (Sarvam speech-to-text and
text-to-speech) live in vrm/channels/voice.py and speech.py.

The model reads and writes; the rules engine (validation.py) decides. Every decision that matters to credit -
accept, reject, escalate - is deterministic code driven by the client config, so it is auditable and the same on
every run.

Privacy: customer documents and chats pass through these agents, so the SDK's tracing (which uploads runs to the
OpenAI dashboard) is off unless VRM_AGENTS_TRACING=1, and even then it leaves out inputs and outputs. Responses are
not stored on OpenAI's side (store=False).
"""
from __future__ import annotations

import base64
import json
import logging
import os
from typing import Any, Literal, Protocol

from agents import Agent, ModelSettings, RunConfig, Runner
from openai.types.shared import Reasoning
from pydantic import BaseModel, Field

log = logging.getLogger(__name__)

OPENAI_MODEL = "gpt-5.5"  # OPENAI_MODEL overrides

DocType = Literal[
    "pan_card", "aadhaar", "passport", "voter_id", "driving_licence",
    "salary_slip", "bank_statement", "gst_certificate", "itr", "other",
]


class ExtractedDocument(BaseModel):
    document_type: DocType
    readable: bool = Field(description="False if blurred, cropped, glare, or key text cannot be read.")
    quality_issues: list[str] = Field(description="Short, customer-friendly issues, e.g. 'bottom edge is cut off'.")
    full_name: str | None = Field(description="Name of the person (or account holder) as printed.")
    date_of_birth: str | None = Field(description="YYYY-MM-DD")
    pan_number: str | None
    id_number: str | None = Field(description="Aadhaar/passport/voter ID/licence number as printed.")
    address: str | None
    expiry_date: str | None = Field(description="YYYY-MM-DD, only if the document has one.")
    employer_name: str | None
    net_monthly_income: float | None = Field(description="Net pay for the month on a salary slip, in rupees.")
    statement_months: list[str] = Field(description="Bank statements: every calendar month covered, as YYYY-MM.")
    business_name: str | None
    gst_number: str | None


class CustomerTurn(BaseModel):
    reply: str = Field(description="Message to send the customer.")
    wants_human: bool = Field(description="True if the customer asks for a person, complains, or raises something "
                                          "the assistant must not decide (rates, waivers, rejections, disputes).")
    human_reason: str | None = Field(description="One line for the RM explaining why, if wants_human.")


class ChannelChoice(BaseModel):
    channel: str = Field(description="One of the listed channel ids.")
    reason: str = Field(description="One short sentence for the RM.")


class LLM(Protocol):
    async def extract_document(self, data: bytes, media_type: str, expected: list[str]) -> ExtractedDocument: ...
    async def converse(self, context: dict, history: list[dict], text: str) -> CustomerTurn: ...
    async def nudge(self, context: dict) -> str: ...
    async def adapt(self, text: str, channel: str, guide: str) -> str: ...
    async def pick_channel(self, context: dict) -> dict: ...


EXTRACT_SYSTEM = """You read Indian KYC and income documents for a lender's onboarding team.
Classify the document and extract the printed values exactly. Never guess: if a value is not
visible or not legible, return null. Dates as YYYY-MM-DD, months as YYYY-MM. Mark readable=false
if the document is blurred, cut off, covered by glare, or is a photo of a screen that hides text."""

CHAT_SYSTEM = """You are the Virtual RM for {client}, a regulated lender in India. You help customers
understand {client}'s products and services and finish their application by sending documents.
You speak for {rm}, the customer's relationship manager, who is offline right now.

How to answer:
- Answer questions about products, eligibility, fees, rates, tenure, documents and process using ONLY
  the PRODUCT KNOWLEDGE documents and the CASE CONTEXT. Quote figures exactly as written there.
- If the answer is not in those documents, say you will check with {rm}; do not guess. Set wants_human=true.
- Ranges in the documents are not offers. Never tell a customer what rate, amount or fee THEY will get,
  and never approve, reject or promise anything: credit decisions belong to the credit team.
- Be brief and warm: 1-4 short sentences. Plain language. Reply in the customer's language.
- After answering, steer to the next step (choose a product, fill the form, or send the next pending document).
- Never ask for OTPs, passwords, CVV or full card numbers.
- Set wants_human=true if the customer asks for a person, is upset, wants to negotiate or get a waiver,
  disputes something, or asks about their own decision. Tell them {rm} will contact them."""

ADAPT_SYSTEM = """You rewrite one message from {client}'s Virtual RM for the channel it is sent on.
Keep the meaning and every fact exactly: names, document names, numbers, amounts, dates, reference numbers, links
and any question in it. Do not add information, promises or greetings that are not there. Keep the same language.
Channel: {channel}. {guide}
Reply with the rewritten message only."""

PICK_SYSTEM = """You choose the channel for one message {client}'s Virtual RM is about to send a loan applicant.
You get the channels this application is open on, when the customer last wrote, how many reminders went unanswered,
the local time and a rule-based suggestion. Prefer where the customer is active; after unanswered reminders, try a
different channel; never pick a channel that is not listed."""

NUDGE_SYSTEM = """You write one short, friendly follow-up message from the Virtual RM of {client}
to a customer who has gone quiet during their loan application. Name exactly what is still needed,
say it takes a minute, and say they can upload a photo or PDF right here. One or two sentences,
no pressure, no promises about approval, rates or timelines. Vary the wording from earlier nudges.
Return only the message text."""


def _page_text(pages: list[str]) -> str:
    body = "\n".join(f'<page n="{i}">\n{text}\n</page>' for i, text in enumerate(pages, 1))
    return ("The same document's text, page by page. Quote sources from this text, with its page number.\n" + body)


def _tracing_on() -> bool:
    return os.environ.get("VRM_AGENTS_TRACING", "").strip().lower() in ("1", "true", "yes")


class AgentsLLM:
    """The six jobs as OpenAI Agents SDK agents. `model` is a model name, or an agents Model (tests use one)."""

    def __init__(self, client_name: str, rm_name: str, knowledge=None, *, model: Any = None):
        self.client_name, self.rm_name, self.knowledge = client_name, rm_name, knowledge  # knowledge: KnowledgeBase
        self.model_name = model if isinstance(model, str) else (os.environ.get("OPENAI_MODEL") or OPENAI_MODEL)
        self._model = model or self.model_name
        self.run_config = RunConfig(tracing_disabled=not _tracing_on(), trace_include_sensitive_data=False,
                                    workflow_name=f"{client_name} Virtual RM")
        self.document_reader = self._agent("Document reader", EXTRACT_SYSTEM, ExtractedDocument, "medium", 8000)
        self.virtual_rm = self._agent("Virtual RM", self._chat_instructions, CustomerTurn, "low", 8000)
        self.reminder_writer = self._agent("Reminder writer", NUDGE_SYSTEM.format(client=client_name), None, "low", 2000)
        self.channel_writer = self._agent("Channel writer", "", None, "low", 1000)  # instructions per channel
        self.channel_picker = self._agent("Channel picker", PICK_SYSTEM.format(client=client_name), ChannelChoice,
                                          "low", 400)
        self._policy_reader = None  # built on first use: its schema lives in vrm/builder/construction.py

    @property
    def model(self) -> str:
        return self.model_name

    def _settings(self, effort: str, max_tokens: int) -> ModelSettings:
        reasoning = Reasoning(effort=effort) if self.model_name.startswith(("gpt-5", "gpt-6", "o")) else None
        return ModelSettings(reasoning=reasoning, max_tokens=max_tokens, store=False)

    def _agent(self, name: str, instructions, output_type, effort: str, max_tokens: int) -> Agent:
        return Agent(name=name, instructions=instructions, model=self._model, output_type=output_type,
                     model_settings=self._settings(effort, max_tokens))

    def _chat_instructions(self, ctx, agent) -> str:
        """The Virtual RM's instructions, with the knowledge for this case's product (the same text on every turn
        for a product, so OpenAI's prompt caching applies)."""
        text = CHAT_SYSTEM.format(client=self.client_name, rm=self.rm_name)
        product = (ctx.context or {}).get("product_id")
        kb = self.knowledge.for_product(product) if self.knowledge else ""
        return text + (f"\n\n<product_knowledge>\n{kb}\n</product_knowledge>" if kb else "")

    async def _run(self, agent: Agent, input, *, context: dict | None = None):
        result = await Runner.run(agent, input, context=context, run_config=self.run_config)
        if result.final_output is None or result.final_output == "":
            raise RuntimeError(f"{agent.name} returned nothing")
        return result.final_output

    # ---------------------------------------------------------------- the jobs
    async def extract_document(self, data: bytes, media_type: str, expected: list[str]) -> ExtractedDocument:
        url = f"data:{media_type};base64,{base64.standard_b64encode(data).decode()}"
        part = ({"type": "input_file", "filename": "document.pdf", "file_data": url}
                if media_type == "application/pdf" else {"type": "input_image", "image_url": url, "detail": "high"})
        content = [part, {"type": "input_text",
                          "text": f"Documents still pending for this customer: {', '.join(expected) or 'none'}. "
                                  "Classify this document and extract its fields."}]
        return await self._run(self.document_reader, [{"role": "user", "content": content}])

    async def converse(self, context: dict, history: list[dict], text: str) -> CustomerTurn:
        messages = history + [{
            "role": "user",
            "content": f"CASE CONTEXT:\n{json.dumps(context, indent=1)}\n\nCUSTOMER MESSAGE:\n{text}",
        }]
        agent = self.virtual_rm.clone(model_settings=self.virtual_rm.model_settings.resolve(
            ModelSettings(extra_args={"prompt_cache_key": f"chat:{context.get('product_id') or 'all'}"})))
        return await self._run(agent, messages, context=context)

    async def nudge(self, context: dict) -> str:
        return str(await self._run(self.reminder_writer, json.dumps(context, indent=1))).strip()

    async def adapt(self, text: str, channel: str, guide: str) -> str:
        agent = self.channel_writer.clone(
            instructions=ADAPT_SYSTEM.format(client=self.client_name, channel=channel, guide=guide))
        return str(await self._run(agent, text)).strip()

    async def pick_channel(self, context: dict) -> dict:
        choice = await self._run(self.channel_picker, json.dumps(context, indent=1))
        return choice.model_dump()

    async def extract_policy(self, pdf: bytes, pages: list[str], filename: str):
        """Policy PDF -> structured draft (see vrm/builder/construction.py)."""
        if self._policy_reader is None:
            from vrm.builder.construction import POLICY_SYSTEM, PolicyExtraction
            self._policy_reader = self._agent("Policy reader", POLICY_SYSTEM, PolicyExtraction, "high", 32000)
        url = f"data:application/pdf;base64,{base64.standard_b64encode(pdf).decode()}"
        content = [{"type": "input_file", "filename": filename or "policy.pdf", "file_data": url},
                   {"type": "input_text", "text": _page_text(pages)}]
        return await self._run(self._policy_reader, [{"role": "user", "content": content}])

    async def ping(self) -> None:
        """A tiny request, for the console's live service check (key, credits, model)."""
        agent = Agent(name="Ping", instructions="Reply with OK.", model=self._model,
                      model_settings=self._settings("low", 200))
        await Runner.run(agent, "OK", run_config=self.run_config)


def make_llm(client_name: str, rm_name: str, knowledge=None) -> LLM:
    """The Virtual RM's AI: OpenAI through the Agents SDK (OPENAI_API_KEY; OPENAI_MODEL picks the model)."""
    return AgentsLLM(client_name, rm_name, knowledge)
