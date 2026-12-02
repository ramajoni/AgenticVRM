"""Client configuration: products, document requirements, nudge and validation rules.

Each loaded file gets a content-hash version. Cases pin the version they started on, so a later
change to the file never changes the rules of a case already in flight.
"""
from __future__ import annotations

import hashlib
from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, Field, PrivateAttr, field_validator


def matches(when: dict, profile: dict) -> bool:
    """A condition such as {employment_type: salaried} or {employment_type: [self_employed, professional]}."""
    for key, wanted in when.items():
        value = profile.get(key)
        if value is None or value not in (wanted if isinstance(wanted, list) else [wanted]):
            return False
    return True


class DocumentRequirement(BaseModel):
    id: str
    name: str
    accepted_types: list[str]
    required_fields: list[str] = Field(default_factory=list)
    check_expiry: bool = False
    months_required: int | None = None  # bank statements: distinct months needed
    # Conditional requirement: applies only when the applicant's profile matches, e.g.
    # {employment_type: salaried} or {employment_type: [self_employed, professional]}.
    when: dict[str, str | list[str]] = Field(default_factory=dict)
    # Answers to customers' questions about this document (vrm/core/doc_guide.py has sensible defaults per type):
    why: str | None = None             # why the lender needs it
    alternatives: str | None = None    # what else is accepted, in words ("I don't have a salary slip")

    def applies(self, profile: dict) -> bool:
        return matches(self.when, profile)


class ApplicantField(BaseModel):
    """A fact about the applicant that decides which requirements apply. Asked only if the CRM did not send it."""
    id: str
    question: str
    options: dict[str, str]  # value -> label shown to the customer


class Eligibility(BaseModel):
    min_age: int | None = None
    max_age: int | None = None
    min_monthly_income: float | None = None


class FormField(BaseModel):
    """One input on the product's application form (rendered with A2UI)."""
    id: str
    label: str
    type: Literal["text", "long_text", "number", "date", "choice", "email", "phone", "consent"] = "text"
    required: bool = True
    placeholder: str | None = None
    pattern: str | None = None           # regex the value must match (text types)
    pattern_message: str | None = None
    min: float | None = None             # number fields
    max: float | None = None
    options: list[str] = Field(default_factory=list)  # choice fields
    prefill: str | None = None           # case attribute to prefill from, e.g. full_name
    # Cross-check against a field extracted from an uploaded document; a mismatch goes to the RM.
    verify_against: str | None = None    # e.g. pan_number, date_of_birth, net_monthly_income
    tolerance: float = 0.0               # numbers: allowed relative difference (0.2 = 20%)
    # Dynamic: shown only to matching applicants (like conditional documents), and not asked when the application
    # already knows the value: from the CRM or chat (prefill, or the same id), the applicant facts, or an accepted
    # document (verify_against). A field a pending document will answer is asked only if the document does not.
    when: dict[str, str | list[str]] = Field(default_factory=dict)
    question: str | None = None          # how the Virtual RM asks it in chat; default: built from the label
    ask_if_known: bool = False           # True: ask even when known (the form page shows the known value)

    def applies(self, profile: dict) -> bool:
        return matches(self.when, profile)


class Product(BaseModel):
    name: str
    description: str = ""
    eligibility: Eligibility = Field(default_factory=Eligibility)
    documents: list[DocumentRequirement]
    form_fields: list[FormField] = Field(default_factory=list)
    form_mode: Literal["page", "chat"] = "page"  # page: a form link; chat: the Virtual RM asks the questions in chat
    applicant_fields: list[ApplicantField] = Field(default_factory=list)

    def form_fields_for(self, profile: dict) -> list[FormField]:
        return [f for f in self.form_fields if f.applies(profile)]

    def documents_for(self, profile: dict) -> list[DocumentRequirement]:
        return [d for d in self.documents if d.applies(profile)]

    def missing_applicant_field(self, profile: dict) -> ApplicantField | None:
        return next((f for f in self.applicant_fields if not profile.get(f.id)), None)


class ClientInfo(BaseModel):
    id: str
    name: str
    rm_name: str = "your relationship manager"
    support_phone: str = ""
    timezone: str = "Asia/Kolkata"
    # First message when a customer opens their link or starts a chat. Placeholders: {greeting} ("Hello Asha"),
    # {client}, {rm}, {product} (product name, or "loan"), {ref} (the case reference). Empty = the built-in wording.
    welcome: str | None = None

    @property
    def rm_name_cap(self) -> str:
        """The RM's name at the start of a sentence ("your relationship manager" -> "Your relationship manager")."""
        return self.rm_name[:1].upper() + self.rm_name[1:]


class NudgeConfig(BaseModel):
    enabled: bool = True
    idle_minutes: int = 60
    check_every_seconds: int = 120
    max_nudges: int = 3
    allowed_hours: tuple[int, int] = (9, 20)


class ValidationConfig(BaseModel):
    name_match_threshold: float = 0.8
    max_retries_per_document: int = 3


class WhatsAppConfig(BaseModel):
    reengage_template: str | None = None
    rm_alert_template: str | None = None
    outreach_template: str | None = None  # first message to a customer added in the CRM (2 params: name, product)
    template_language: str = "en"


class EmailConfig(BaseModel):
    subject: str = "Your {client} loan application - documents"
    poll_seconds: int = 60
    require_sender_auth: bool = True


class SmsConfig(BaseModel):
    """Karix SMS. India's DLT rules: the text must match a template registered on DLT (and whitelisted with Karix)
    exactly. Placeholders: {name}, {loan_no}, {link}, {client}, {ref}."""
    link_text: str = ("Dear {name}, your {client} loan application {loan_no} needs a few documents. "
                      "Send them securely here: {link}")
    # A reminder or RM message for a customer on the web chat: a notice with the link (the message itself is emailed).
    # Must also be registered on DLT. Unset: link_text is used.
    notice_text: str | None = None
    type: str | None = None  # Karix message type if your account needs one, e.g. PLAIN or TM


class KarixWhatsAppConfig(BaseModel):
    """Karix WhatsApp: the approved template that carries the chat link, and its parameters in order
    (name, loan_no, link, client, ref)."""
    link_template: str | None = None
    link_parameters: list[str] = Field(default_factory=lambda: ["name", "loan_no", "link"])
    notice_template: str | None = None  # for reminders and RM messages ("you have a new message"); unset: link_template


class StyleConfig(BaseModel):
    """The same content, shaped for each channel (vrm/channels/style.py). Channel ids: wa, tg, em, sms, voice."""
    llm_rewrite: list[str] = Field(default_factory=lambda: ["wa", "tg", "em", "sms", "voice"])  # AI rewrites long ones
    min_length: int = 180              # shorter messages are only reformatted by rules
    limits: dict[str, int] = Field(default_factory=lambda: {"wa": 700, "tg": 1000, "sms": 300, "voice": 320})
    llm_picker: bool = True            # the AI may choose the channel for reminders and RM messages (rules otherwise)


class ChannelsConfig(BaseModel):
    whatsapp: WhatsAppConfig = Field(default_factory=WhatsAppConfig)
    email: EmailConfig = Field(default_factory=EmailConfig)
    sms: SmsConfig = Field(default_factory=SmsConfig)
    karix_whatsapp: KarixWhatsAppConfig = Field(default_factory=KarixWhatsAppConfig)
    style: StyleConfig = Field(default_factory=StyleConfig)


class CrmConfig(BaseModel):
    """New CRM records (e.g. an EspoCRM Lead) start an outreach conversation.

    "tg" or "wc" first: the case waits, unbound, for the customer to open a signed link to Telegram ("tg") or
    the web chat ("wc"). The link is written back to the CRM record; with email_link it is also emailed.
    """
    channel_preference: list[Literal["tg", "wc", "wa", "em"]] = Field(default_factory=lambda: ["wa", "em"])
    email_link: bool = False             # email the welcome and the chat link when a case is created
    default_country_code: str = "91"     # prefixed to 10-digit phone numbers that have none
    product_field: str | None = None     # record attribute holding the product id or name, e.g. cLoanProduct
    profile_fields: dict[str, str] = Field(default_factory=dict)  # applicant field -> record attribute
    application_no_field: str | None = None  # record attribute holding the loan application number


class ConsentConfig(BaseModel):
    """Asked when a customer binds to a case through a link, before anything is collected."""
    required: bool = False
    version: str = "1"
    text: str = ("I agree that {client} may contact me on this channel about my application and process "
                 "the details and documents I share for it.")


class DestinationConfig(BaseModel):
    """Where a validated case package is delivered. Delivered means acknowledged, never merely sent."""
    url: str                                   # POST target; GET <url>/<idempotency key> checks a past delivery
    name: str = "receiving system"
    api_key_env: str | None = "DESTINATION_API_KEY"
    auth_header: str = "X-Api-Key"
    trigger: Literal["auto", "manual"] = "auto"  # auto: deliver as soon as a case is ready
    timeout_seconds: float = 15
    max_attempts: int = 5
    retry_seconds: int = 60                    # first retry delay; doubles each attempt


class OpenAIVoiceConfig(BaseModel):
    """Voice on OpenAI: used for each part of `voice` set to openai. Keys live in the environment."""
    speech_to_text: str = "gpt-transcribe"     # voice notes
    text_to_speech: str = "gpt-4o-mini-tts"    # spoken replies and voice mode
    tts_voice: str = "coral"
    realtime_model: str = "gpt-realtime-2.1"   # phone calls (OpenAI Realtime over SIP)
    realtime_voice: str = "marin"
    # The calling agent's script: the text between the first two '---' lines of this file, with {{variable}}
    # placeholders filled from agent_variables and the case (customer_name, documents_needed, application_no ...).
    # The same file as the Sarvam agent's prompt, so both providers follow one script.
    agent_prompt: str | None = None
    # Calls whose caller is known only by their number (no signed token from a call we placed). Off: such calls are
    # rejected. On: they are answered without any application details, since a caller number can be spoofed.
    inbound_calls: bool = False
    max_call_seconds: int = 420                # the call is ended after this long
    no_answer_minutes: int = 10                # an outbound call that never connected counts as unanswered

    @field_validator("agent_prompt")
    @classmethod
    def _script_in_voice_folder(cls, v: str | None) -> str | None:
        """The script is sent to the AI as instructions, so it may only be a .md file under config/voice/ (never,
        say, the .env file)."""
        if v is None:
            return v
        parts = v.replace("\\", "/").split("/")
        if v.startswith(("/", "\\")) or ":" in v or ".." in parts or parts[:2] != ["config", "voice"] \
                or not v.endswith(".md"):
            raise ValueError("agent_prompt must be a .md file under config/voice/")
        return v


class VoiceConfig(BaseModel):
    """Voice: speech in the chat and phone calls, each on Sarvam or OpenAI. Credentials live in the environment."""
    speech: Literal["sarvam", "openai"] = "sarvam"  # voice notes, spoken replies and voice mode in the chat
    calls: Literal["sarvam", "openai"] = "sarvam"   # phone calls: Sarvam voice agent, or OpenAI Realtime over SIP
    openai: OpenAIVoiceConfig = Field(default_factory=OpenAIVoiceConfig)
    allowed_hours: tuple[int, int] = (9, 20)   # local hours [start, end) when calls may be placed
    initial_language: str | None = None        # e.g. Hindi; None = the agent's default
    # Sarvam agent variable <- Virtual RM value. Values: customer_name, first_name, phone, product,
    # documents_needed (still pending), document_status, client_name, rm_name, case_id.
    # Only list variables the agent defines.
    agent_variables: dict[str, str] = Field(default_factory=lambda: {
        "customer_name": "customer_name", "product": "product", "documents_needed": "documents_needed"})
    summary_variable: str | None = None        # agent variable holding its end-of-call summary, e.g. call_summary
    call_new_leads: bool = False               # Telegram-first leads: also phone them as soon as they arrive


class ClientConfig(BaseModel):
    client: ClientInfo
    nudge: NudgeConfig = Field(default_factory=NudgeConfig)
    validation: ValidationConfig = Field(default_factory=ValidationConfig)
    products: dict[str, Product]
    channels: ChannelsConfig = Field(default_factory=ChannelsConfig)
    crm: CrmConfig = Field(default_factory=CrmConfig)
    voice: VoiceConfig = Field(default_factory=VoiceConfig)
    consent: ConsentConfig = Field(default_factory=ConsentConfig)
    destination: DestinationConfig | None = None
    _version: str = PrivateAttr(default="unversioned")
    _source: str = PrivateAttr(default="")

    @property
    def version(self) -> str:
        return self._version

    @property
    def source(self) -> str:
        return self._source


def parse_config(text: str) -> ClientConfig:
    cfg = ClientConfig.model_validate(yaml.safe_load(text))
    cfg._version = "cfg-" + hashlib.sha256(text.encode("utf-8")).hexdigest()[:12]
    cfg._source = text
    return cfg


def load_config(path: str | Path) -> ClientConfig:
    return parse_config(Path(path).read_text(encoding="utf-8"))
