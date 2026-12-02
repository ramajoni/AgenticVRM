"""The AI layer on the OpenAI Agents SDK: what each agent is sent and what it gives back - the SDK's own scripted
model stands in for OpenAI, no network."""
import json

from agents.agent_output import AgentOutputSchema
from agents.testing import ScriptedModel, assistant_message

from tests.helpers import PAN
from vrm.builder.construction import PolicyExtraction
from vrm.core.knowledge import KnowledgeBase
from vrm.core.llm import AgentsLLM, CustomerTurn, ExtractedDocument, make_llm


def ai(*replies, monkeypatch=None):
    """An AgentsLLM whose agents get these replies, in order (JSON text for structured outputs)."""
    model = ScriptedModel([[assistant_message(r if isinstance(r, str) else json.dumps(r))] for r in replies])
    return AgentsLLM("Northstar", "Anjali", KnowledgeBase("config/knowledge"), model=model), model


async def test_documents_go_to_the_reader_as_pdf_or_image_and_come_back_structured():
    llm, model = ai(PAN.model_dump(), PAN.model_dump())
    doc = await llm.extract_document(b"%PDF-1.4", "application/pdf", ["PAN card"])
    assert isinstance(doc, ExtractedDocument) and doc.pan_number == "ABCDE1234F"
    await llm.extract_document(b"\xff\xd8jpeg", "image/jpeg", [])
    pdf, img = (call.input[0]["content"][0] for call in model.calls)
    assert pdf["type"] == "input_file" and pdf["file_data"].startswith("data:application/pdf;base64,")
    assert img["type"] == "input_image" and img["image_url"].startswith("data:image/jpeg;base64,")
    first = model.calls[0]
    assert "KYC and income documents" in first.system_instructions
    assert first.output_schema.name() == "ExtractedDocument" and first.output_schema.is_strict_json_schema()
    assert first.model_settings.reasoning.effort == "medium" and first.model_settings.store is False


async def test_the_virtual_rm_answers_with_the_products_knowledge_and_a_stable_cache_key():
    llm, model = ai({"reply": "The processing fee is up to 2%.", "wants_human": False, "human_reason": None})
    turn = await llm.converse({"product_id": "business_loan"}, [{"role": "assistant", "content": "Hi"}], "fee?")
    assert isinstance(turn, CustomerTurn) and turn.reply.startswith("The processing fee")
    call = model.last_call
    assert "PRODUCT KNOWLEDGE" in call.system_instructions and "Business Loan" in call.system_instructions
    assert call.model_settings.extra_args == {"prompt_cache_key": "chat:business_loan"}
    assert call.input[0]["role"] == "assistant" and "CUSTOMER MESSAGE:\nfee?" in call.input[-1]["content"]


async def test_reminder_channel_writer_and_channel_picker():
    llm, model = ai(" Still need your PAN card - a photo here works. ", "• PAN card",
                    {"channel": "tg", "reason": "They wrote on Telegram an hour ago."})
    assert await llm.nudge({"documents_pending": ["PAN card"]}) == "Still need your PAN card - a photo here works."
    assert await llm.adapt("- PAN card", "WhatsApp", "Use bullets.") == "• PAN card"
    assert "Channel: WhatsApp. Use bullets." in model.calls[1].system_instructions
    assert await llm.pick_channel({"channels": ["tg", "wc"]}) == {"channel": "tg",
                                                                  "reason": "They wrote on Telegram an hour ago."}
    assert model.calls[2].output_schema.name() == "ChannelChoice"  # structured: no JSON fished out of free text


def test_settings_tracing_and_the_policy_schema(monkeypatch):
    monkeypatch.delenv("VRM_AGENTS_TRACING", raising=False)
    monkeypatch.setenv("OPENAI_MODEL", "gpt-4.1")
    llm = make_llm("N", "A")
    assert isinstance(llm, AgentsLLM) and llm.model == "gpt-4.1"
    assert llm.document_reader.model_settings.reasoning is None  # gpt-4.x has no reasoning setting
    assert llm.run_config.tracing_disabled and not llm.run_config.trace_include_sensitive_data  # private by default
    monkeypatch.setenv("VRM_AGENTS_TRACING", "1")
    assert not make_llm("N", "A").run_config.tracing_disabled
    assert AgentOutputSchema(PolicyExtraction).json_schema()["type"] == "object"  # strict schema builds
