# Ajoni Virtual RM: POC

A Virtual RM for banks and NBFCs:
- collects and validates loan documents
- answers product questions from the client's own product documents
- collects application details through a form generated from config
- nudges customers who go quiet
- hands hard cases to the human RM with context

It runs on **web chat (and a chat widget for any website), Telegram, WhatsApp, SMS and email**. The AI runs on the
**OpenAI Agents SDK**; voice (phone calls and speech in the chat) runs on **Sarvam or OpenAI**, chosen in the
configuration.

## What it does

| Capability | How |
|---|---|
| **Collection and validation** | Customers send photos or PDFs on any channel. The Document reader agent classifies each one and extracts its fields. Deterministic rules from the config decide whether to accept, reject or escalate. |
| **Conversational answers** | Questions about products, fees, eligibility and process are answered by the Virtual RM agent using only the client's documents in `config/knowledge/` (brochures, FAQs, terms). Anything not covered there, and any negotiation or complaint, goes to the RM. |
| **Application form (A2UI)** | Each product's `form_fields` in the config become an A2UI v1.0 form, sent as a signed link in chat. The same rules are checked in the browser and again on the server. Form answers are cross-checked against the documents (PAN, date of birth, salary), and mismatches go to the RM. |
| **Nudges** | Idle customers get a reminder written by the Reminder writer agent, sent only within allowed hours. On WhatsApp, a pre-approved template is used once the 24-hour window has closed. |
| **RM handoff** | Real-time alerts to the RM on any channel. The RM can send `briefing` for a ranked summary of open cases, or `case <id>` for one case's full timeline. |
| **CRM outreach** | When someone adds a Lead in EspoCRM, a signed webhook opens a case and the Virtual RM writes to the customer first: WhatsApp (an approved template, since the customer has not written yet) or email. A repeat lead for an open case is ignored. |

**The AI reads and writes; the rules decide.** Accept, reject and escalate decisions are plain Python driven by the YAML
config, so every outcome is explainable and repeatable. The AI never approves, rejects or quotes a customer-specific rate.

**Look and feel.** The console, the customer chat, the chat widget and the form page follow the Ajoni Technologies
theme (ajonitech.com): navy and slate text, teal and cyan accents, the Inter typeface, pill buttons and soft rounded
cards, in light and dark. The console carries the Ajoni logo (`static/brand/`); the customer-facing pages carry the
client's name only.

**AI on the OpenAI Agents SDK** (`vrm/core/llm.py`): one agent per job, each with strict structured output -
Document reader, Virtual RM (answers), Reminder writer, Channel writer (the message shaped per channel), Channel
picker and Policy reader (policy PDF to draft configuration). `OPENAI_API_KEY` is required; `OPENAI_MODEL` picks the
model (default `gpt-5.5`). Customer documents and chats pass through these agents, so the SDK's tracing is off
unless `VRM_AGENTS_TRACING=1` (and then without inputs and outputs), and responses are not stored at OpenAI
(`store=False`).

**Voice: Sarvam or OpenAI, part by part** (`voice` in the client configuration):

| Setting | `sarvam` | `openai` |
| --- | --- | --- |
| `voice.speech`: voice notes, spoken replies, voice mode | Sarvam speech-to-text, translation, text-to-speech (`SARVAM_SPEECH_API_KEY`) | OpenAI transcription and speech models, with a Translator agent (`OPENAI_API_KEY`) |
| `voice.calls`: phone calls | The Sarvam voice agent places the call (Sarvam's phone line) | OpenAI Realtime over SIP (`OPENAI_PROJECT_ID`, `OPENAI_WEBHOOK_SECRET`), carried by a telephony provider |

Both call providers follow one script, `voice.openai.agent_prompt` (the Sarvam agent's prompt file, filled with the
case's facts), and both put the result on the case the same way: transcript, summary, notes, then the written
follow-up. OpenAI does not dial phones: a telephony provider (Twilio, Exotel, Plivo...) carries the call over SIP to
`sip:<OPENAI_PROJECT_ID>@sip.api.openai.com;transport=tls`. Outbound calls need that provider's dialer
(`TELEPHONY_PROVIDER`; none is built in yet, so until then the customer gets the written follow-up and the console says
why). A call is answered with the customer's facts only when it carries the signed, expiring, single-use token of a
call this server placed (header `X-VRM-Case`, bound to that call by a nonce and claimed once). Calls known only by the caller's number are rejected unless
`voice.openai.inbound_calls` is on, and even then are answered without any application details (a caller number can be
spoofed): the agent offers a call back from the RM. `voice.openai.agent_prompt` must be a `.md` file under
`config/voice/`, since its text is sent to the AI. In the OpenAI
project, set the webhook for `realtime.call.incoming` to `<PUBLIC_BASE_URL>/voice/openai/webhook`. Models and voices
are in `voice.openai` (`speech_to_text`, `text_to_speech`, `tts_voice`, `realtime_model`, `realtime_voice`).

**Integrated communication.** One application is one conversation, whichever channel the customer uses: web chat or
the website widget, Telegram, WhatsApp, SMS or email. The welcome and chat link go to the customer's phone on the first
channel that works (Telegram if they shared their number with the bot, else WhatsApp, else SMS) and by email. A web
page cannot notify anyone, and a customer who has not opened their link has no chat yet, so reminders and RM messages
for them follow up the same way: a notice with the chat link on their phone (WhatsApp, else SMS; approved templates,
since free text is not allowed there: `channels.karix_whatsapp.notice_template`, `channels.sms.notice_text`) and the
whole message by email. Telegram and WhatsApp conversations get messages directly. The console's reply box says where
a message will go.

## The console (Virtual RM OS)

`/console` is the operator UI for RMs and ops teams, served by the same server. It reads live data from the engine.

| Screen | What it's for |
|---|---|
| **Overview** | Open, escalated and completed cases; what the agent did in the last 24 hours; the application funnel; the channel mix; the cases to look at first |
| **Needs you** | Escalated cases, oldest first, each tagged with its reason (Trust, Mismatch, Competition, Unresponsive, Eligibility...). From here the RM can reply on the customer's own channel, **move to credit**, **hand back to the Virtual RM** (nudging resumes) or **close** |
| **Cases** | Every case, filterable by stage, channel and search. Each case shows its documents with validation results and the fields the agent read, the form answers, and the full conversation across channels |
| **Agent activity** | A live feed of everything the agent reads, checks, sends, nudges and escalates |
| **Configuration** | Products and document rules; a **live A2UI preview** of each form with its field rules; the knowledge-base files; channel status and templates; nudge and validation rules. Read-only in this version |

Set `CONSOLE_KEY` to enable it. Everyone signs in with a **username and password** (`vrm/console/accounts.py`):

- **First admin:** the first time, the sign-in page asks for the console key and creates the admin account. Admins
  then add RMs and other admins under Configuration > **Users**, where they can also disable accounts and reset
  passwords. Each user can change their own password.
- **Passwords** are scrypt hashes with a per-user salt, at least 10 characters.
- **Sessions** are HttpOnly, SameSite=Strict cookies that last 12 hours. API calls also need an `X-Console: 1`
  header, so another site cannot act for a signed-in user.
- **Lockout:** five wrong passwords lock a username for 10 minutes.
- **Approvals** (policies, form edits, issue decisions) record the signed-in username, so the approver really is
  someone other than the maker. RM actions on a case (close, hand back, approve delivery, call, email link, add
  customer) are logged with the person's name.
- **Scripts** can still call the API with the console key in `X-Console-Key`.

To see the console with realistic data and no API key, replay the
teaser's overnight story (Priya, Imran, Neha, Vikram, Arjun, Kavya, Rohit) through the real engine:

```bash
python scripts/seed_demo.py demo.db
CONSOLE_KEY=demo VRM_DB=demo.db PUBLIC_BASE_URL=http://localhost:8000 FORM_SECRET=demo python main.py
# open http://localhost:8000/console  (first time: set up the admin with the key "demo")
```

![Overview](docs/screenshots/overview.png)
![Needs you](docs/screenshots/needs-you.png)

## How the client configures it

Everything a bank or NBFC sets up lives in one file, `config/<client>.yaml`, plus a folder of documents:

```yaml
products:
  personal_loan:
    eligibility: {min_age: 21, max_age: 60, min_monthly_income: 25000}
    documents:                      # what to collect, and the rules for each document
      - {id: pan, name: PAN card, accepted_types: [pan_card], required_fields: [full_name, pan_number]}
      - {id: bank_statement, name: Bank statement, accepted_types: [bank_statement], months_required: 6}
    form_fields:                    # becomes the A2UI form
      - {id: pan_number, label: PAN, pattern: "^[A-Z]{5}[0-9]{4}[A-Z]$", verify_against: pan_number}
      - {id: monthly_income, label: Net monthly salary, type: number, verify_against: net_monthly_income, tolerance: 0.2}
      - {id: tenure_months, label: Tenure, type: choice, options: ["12", "24", "36"]}
nudge:    {idle_minutes: 60, max_nudges: 3, allowed_hours: [9, 20]}
channels: {whatsapp: {reengage_template: vrm_document_reminder}}
```

Field types are `text`, `long_text`, `number`, `date`, `choice`, `email`, `phone` and `consent`.

```
config/knowledge/_common/        applies to every product (support, grievance, policies)
config/knowledge/personal_loan/  one folder per product id (.md, .txt or .pdf)
```
The documents included are **sample content**; replace them with the client's real ones.

## How the code is organised

```
 Customers, RMs, bots                       vrm/channels/                     vrm/core/
 ───────────────────                        ─────────────                     ─────────
 web chat · Telegram · WhatsApp ─┐
 email · SMS · voice calls       ├──▶  a channel turns each event   ──▶  Engine decides what happens next
 other bots (REST, A2A)         ─┘     into an Engine call               (rules first, AI where it helps),
                                                                          keeps one case per loan (Store)
                        ◀── Dispatcher sends each reply to the right channel, shaped for it ◀──┘

 vrm/integrations/: the CRM creates cases · the case API · delivery to the receiving system
 vrm/console/:      the RM's console (static/console) · vrm/builder/: policy PDF → configuration and agent files
```

```
server.py              starts the server (python main.py): app = create_app()
vrm/app.py             how the parts are put together, in reading order: settings, core, channels, links,
                       integrations, console, routes, background loops
vrm/core/              the brain: one case per loan application, one conversation whatever the channel
  engine/                what the Virtual RM does, one file per topic:
    base.py                state, configuration per case, shared helpers, the Outbound message
    cases.py               starting a case, binding the customer's link, consent, one case on many channels
    conversation.py        a message, button or file arrives: what happens next, answers to questions
    questions.py           who the applicant is, and the application questions (chat or form page)
    documents.py           checking each document, progress, finishing the documents
    outreach.py            first contact, calls, reminders, the RM's briefing
    handoff.py             bringing in a person: escalation with a brief, takeover and hand back
  store.py               SQLite: cases, events (the history), documents, users, settings
  config.py              the client configuration (config/*.yaml): products, documents, questions, channels
  llm.py                 the AI: OpenAI Agents SDK agents, one per job (voice: Sarvam, in channels/)
  validation.py          deterministic document checks and eligibility
  doc_guide.py           answers to questions about the documents
  forms.py · links.py · knowledge.py   application questions · signed links · product knowledge
vrm/channels/          how customers, RMs and bots reach it
  dispatch.py            sends each Outbound message to its channel (picker.py chooses, style.py shapes)
  webchat.py · telegram.py · whatsapp.py · email.py · karix.py · voice.py (Sarvam calls) · openai_voice.py (OpenAI calls) · speech.py (Sarvam or OpenAI)
                         (webchat.py also serves /widget.js: the chat as a button and panel on any website)
  invites.py             the chat link by Telegram, WhatsApp, SMS or email
  form_pages.py          the application form as a web page
  bot_api.py · a2a.py    bots speaking for customers: REST, and the A2A 1.0 protocol
vrm/integrations/      crm.py (EspoCRM) · cases_api.py (/cases) · delivery.py · mock_destination.py · api_docs.py
vrm/console/           api.py (/api) · accounts.py (sign-in) · health.py (live services) · pages.py
vrm/builder/           construction.py (policy PDF → draft) · agent_builder.py (copilot → agent file) · api.py
static/                chat.html · widget.js · widget-demo.html · console/ · form.html · a2ui-renderer.js
config/                client configurations (YAML), knowledge, voice agent prompt, saved agent files
tests/                 one file per area; no network (helpers.py has the fake AI)
```

| To change... | Look in |
|---|---|
| what the Virtual RM says or does in a conversation | `vrm/core/engine/` (start with `conversation.py`) |
| products, documents, questions, welcome text, reminders | the client configuration, `config/sbi_securities_poc.yaml` |
| how a document is checked | `vrm/core/validation.py`, `vrm/core/engine/documents.py` |
| answers to "why do you need my PAN?" | `vrm/core/doc_guide.py` |
| a channel (web chat, Telegram, ...) | `vrm/channels/<channel>.py` |
| where reminders go, and how messages look per channel | `vrm/channels/picker.py`, `vrm/channels/style.py` |
| what starts and how parts connect | `vrm/app.py` |
| the RM console | `static/console/`, `vrm/console/api.py` |
| the integration API and its docs | `vrm/integrations/cases_api.py`, `vrm/integrations/api_docs.py` |

**New to the code?** Read in this order:
1. `vrm/app.py`, to see how the parts are put together.
2. `vrm/core/engine/__init__.py`, then `conversation.py`.
3. One channel, for example `vrm/channels/webchat.py`.

Every package's `__init__.py` lists its files in a line each.

## Run it

```bash
python3 -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env    # fill in what you have; channels without settings stay off
set -a; . ./.env; set +a
python main.py          # serves on port 8000
```

- **Quickest test, no channels:** run `python simulate.py` to chat with it in the terminal. This needs only `OPENAI_API_KEY`.
- **Forms and WhatsApp need a public URL.** For example, run `ngrok http 8000` and set `PUBLIC_BASE_URL` to the URL it gives you.
- **WhatsApp setup:**
  1. In Meta for Developers, create an app and add WhatsApp. Copy the token and phone number ID.
  2. Set the webhook URL to `<PUBLIC_BASE_URL>/whatsapp/webhook`, with your `WHATSAPP_VERIFY_TOKEN`. Subscribe to `messages`.
  3. Create the two templates named in the config (`vrm_document_reminder` with 2 variables, `vrm_rm_alert` with 1) and get them approved.
- **Email setup:** use a dedicated mailbox with an app password. Inbound mail is trusted only if your mail server recorded DKIM or SPF pass (`require_sender_auth`).
  - **Amazon SES:** set `EMAIL_SMTP_HOST=email-smtp.<region>.amazonaws.com`, plus `EMAIL_SMTP_USER` and `EMAIL_SMTP_PASSWORD`
    (the IAM SMTP credentials, which only work in their own region).
  - **Sender:** `EMAIL_ADDRESS` must be an identity verified in SES. In the SES sandbox, recipients must be verified too.
  - **Replies:** SES has no mailbox, so without `EMAIL_IMAP_HOST` the channel is send-only. Set the IMAP settings of
    the mailbox that receives replies (`EMAIL_PASSWORD` is its password) to make it a two-way thread.
- **RM access:** add the RM's IDs to `RM_IDS`, for example `tg:12345,wa:919800000000,em:anjali@bank.in`. To find a Telegram ID, send `/myid` to the bot.

## CRM outreach (EspoCRM)

A Lead created in EspoCRM, by a person or an import, reaches `POST /crm/espocrm/webhook`. The Virtual RM checks
the `Signature` header, picks the channel (`crm.channel_preference`: WhatsApp if the lead has a phone, else email),
and sends the first message. If the Lead's **Loan product** field is set, the case starts on that product's
checklist. Otherwise the customer picks a product in chat. Telegram is not used, because a bot cannot write first.

1. Install EspoCRM on Linux: `sudo bash install.sh` from
   [espocrm-installer](https://github.com/espocrm/espocrm-installer). On Windows, run it inside WSL Ubuntu.
2. Put `ESPOCRM_URL`, `ESPOCRM_ADMIN_USER` and `ESPOCRM_ADMIN_PASSWORD` in `.env`, then run:
   ```bash
   python scripts/espocrm_setup.py --vrm-url <Virtual RM URL as EspoCRM's server reaches it>
   ```
   This adds the Loan product field to Leads, creates the `Lead.create` webhook, and writes
   `ESPOCRM_WEBHOOK_ID` and `ESPOCRM_WEBHOOK_SECRET` to `.env`. It is safe to run again.
3. EspoCRM refuses webhooks to private addresses. For a local setup, allow the Virtual RM's address on the
   EspoCRM server (the script prints this command):
   `docker exec espocrm php command.php config:set webhookAllowedAddressList '["<host>:<port>"]' --type=json`
4. For WhatsApp, create and get approval for the `vrm_welcome` template (2 variables: name, product), then restart the Virtual RM.

EspoCRM sends webhooks from its *Process Webhook Queue* job, which runs every 2 minutes by default
(Administration > Scheduled Jobs). Expect a delay of up to that long between saving the Lead and the first message.

**Status on the Lead.** The Virtual RM keeps the Lead's *Virtual RM status* (`cVrmStatus`) in step with the case,
checking every 15 seconds and writing only changes:

| Case | `cVrmStatus` |
| --- | --- |
| Link not opened yet | Waiting for customer |
| Customer working through it | In progress: 2 of 3 documents |
| Held for the RM | Needs RM review: <first reason> |
| All documents in, not yet sent | Documents complete |
| Sending / sent to the receiving system | Delivering / Delivered (the acknowledgement goes in `cVrmAck`) |
| Refused by the receiving system | Delivery failed |
| Moved to credit by the RM / closed / STOP | Moved to credit / Closed / Opted out |

A write EspoCRM does not take (for example while it is asleep) is tried again 5 minutes later, so the Lead catches
up on its own. A reference EspoCRM does not have (404, such as a case API `crm_ref` from another system) is logged
once and left alone.

**WSL note:** from inside WSL, the Windows host is the WSL gateway address (`ip route show default`, e.g.
`172.31.80.1`). Run the Virtual RM with `HOST` set to that address, and use it as `--vrm-url`. The address can
change after a reboot. If it does, rerun the setup script and the allow-list command.

### Voice calls first (Sarvam Voice Agents)

With Sarvam configured, a new lead that has a phone number gets a **call** first, from an agent you build on
[agents.sarvam.ai](https://agents.sarvam.ai) (Hindi, Tamil, Telugu and other languages). The Virtual RM places the call
with Sarvam's Instant Outbound API. When the result arrives, the timeline gets the call status, the transcript (in
English) and any agent variables, and the written welcome goes out on WhatsApp or email. A call does not open
WhatsApp's 24-hour window, so that welcome is still a template.

- **Unanswered or refused calls:** the written welcome goes out anyway. If Sarvam refuses the call request, the Virtual RM writes immediately.
- **Calling hours:** outside `voice.allowed_hours` the Virtual RM writes instead of calling.
- **Agent variables:** the agent receives the values mapped in `voice.agent_variables` (customer name, product, the documents
  needed). If the agent sets `needs_rm` (with `needs_rm_reason`) by the end of the call, the case goes to the RM.
- **Calls on any case:** the console shows **📞 Call now** on every case with a phone number, whichever channel
  it is on (Telegram, web chat, WhatsApp) and while it is not opted out. After the call, the customer gets a
  message on that channel: thanks and the next step if they spoke, or "we tried to call you" if not.
  New CRM leads are called automatically only when `voice.call_new_leads: true`.
- **Results without a public URL:** every 60 seconds the Virtual RM also reads finished calls (status, transcript,
  variables) from Sarvam's analytics API. Sarvam can take 10-20 minutes to list an unanswered call there.
- **Webhook security:** Sarvam does not sign its result webhook. Each call carries an HMAC token in `webhook_config.metadata`, and
  the result must match the `attempt_id` of the call that was placed.

Settings (see `.env.example`): `SARVAM_API_KEY`, `SARVAM_ORG_ID`, `SARVAM_WORKSPACE_ID` (from the dashboard URL or Settings),
`SARVAM_APP_ID` (the agent's ··· menu > Copy agent ID), `SARVAM_APP_VERSION` (a committed version), `SARVAM_CONNECTION_ID` and
`SARVAM_AGENT_PHONE` (a telephony connection or rented number in Sarvam), and `SARVAM_WEBHOOK_SECRET`. Results come back to
`<PUBLIC_BASE_URL>/voice/sarvam/webhook`, so `PUBLIC_BASE_URL` must be reachable from the internet (e.g. ngrok).

To try the agent with a case's real variables before any phone line exists, run
`python scripts/talk_to_agent.py` (microphone and speakers), or `--greeting 20` to record its opening without a microphone.
This needs `pip install "sarvam-conv-ai-sdk[all]"`, a development tool that is not in `requirements.txt`.
`voice.summary_variable` (e.g. `call_summary`) names the agent variable whose final value goes on the timeline as the call summary.

## SBI Securities PoC: the case spine

`config/sbi_securities_poc.yaml` runs the first PoC: one **illustrative** product (not SBI policy), synthetic
data, Telegram first, the CRM (EspoCRM) as the simulated system of record, and a mock receiving endpoint.

| Piece | How it works |
|---|---|
| **Case API** | `POST /cases` (CRM reference, product, customer with name, phone and email, known applicant facts, `application_no`) returns a **URID** and the customer's signed links. The same CRM reference **or loan application number** returns the same open case: one loan, one conversation. `GET /cases/{urid}` gives status, outstanding items and delivery state. `POST /cases/{urid}/deliver` delivers a ready case. All calls need `X-Api-Key: CASE_API_KEY`. |
| **Pinned configuration** | Each loaded config gets a content-hash version, stored in the database. A case keeps the version it started on, so editing the YAML never changes a case in flight. |
| **Welcome message** | `client.welcome` in the YAML, with placeholders `{name}`, `{loan_no}` (the lender's application number, or the URID if none was sent), `{documents}` (a bullet list of what this applicant still owes), `{product}`, `{client}`, `{rm}`, `{ref}`. Line breaks are kept. The application number comes from `application_no` in `POST /cases`, or from the lead field named in `crm.application_no_field` (`cLoanApplicationNo`, *Loan application no.*). |
| **Conditional checklist** | `applicant_fields` (e.g. employment type) are asked only if the CRM did not send them. Documents with `when:` apply only to matching applicants: salaried and self-employed applicants get different checklists. |
| **Telegram binding** | A bot cannot write first, so a CRM case waits unbound. The customer opens `t.me/<bot>?start=<token>`; the token is signed and expires, and the URID alone opens nothing. A link binds to one chat only. Consent is asked and recorded before anything is collected. Webhook mode (`TELEGRAM_WEBHOOK_SECRET`) checks Telegram's secret header and ignores repeated update ids. |
| **Opt-out** | `STOP` or `/stop` ends reminders and calls; `START` resumes. Unbound, opted-out, ready and delivered cases are never nudged. |
| **Delivery** | A ready case is packaged (URID, CRM reference, product and config version, applicant facts, form, validated document fields, validation summary, consent record) and sent with an Idempotency-Key. It counts as delivered only on an acknowledgement id. 5xx and connection errors retry with backoff; after a timeout the service asks the destination before resending; a refusal (4xx) goes to the RM. The outcome is written back to the CRM lead. |
| **Mock receiving system** | `/mock/destination` (set `MOCK_DESTINATION_KEY`): stores each package once, acknowledges replays, and can be switched to `fail`, `reject`, `timeout` or `no_ack` through `POST /mock/destination/mode`. |

Run it (after `python scripts/espocrm_setup.py --vrm-url ... --config config/sbi_securities_poc.yaml`):

```bash
VRM_CONFIG=config/sbi_securities_poc.yaml VRM_KNOWLEDGE=config/knowledge_sbi_poc VRM_DB=poc.db CASE_API_KEY=... MOCK_DESTINATION_KEY=... DESTINATION_API_KEY=... FORM_SECRET=... DESTINATION_URL=http://<host>:8000/mock/destination/packages TELEGRAM_BOT_TOKEN=... TELEGRAM_BOT_USERNAME=... CONSOLE_KEY=... python main.py
```

Not in this step yet: the policy-to-agent pipeline (upload a policy, generate and approve the configuration),
stored document files (only extracted fields are kept), malware scanning, and role-based console access.

### Integration API (`/docs`)

Other systems integrate through a documented OpenAPI contract: **`/docs`** (try calls with *Authorize*), **`/redoc`**
(reading), **`/openapi.json`** (for code generators and API gateways). It lists only what another system uses. The
console's and the chat page's own endpoints are internal and left out (`vrm/integrations/api_docs.py`).

| Section | What it covers |
|---|---|
| **Cases** | `POST /cases`, `GET /cases/{urid}`, `POST /cases/{urid}/email-link`, `POST /cases/{urid}/deliver`: typed request and response models, field descriptions, an example request, every error status (`{"detail": ...}`), and the `X-Api-Key` scheme |
| **Webhooks: receiving system** | What the receiving system implements: `delivery-package` (the package schema, `Idempotency-Key`, answer with an `ack_id`, which statuses are retried) and `delivery-check` (`GET {url}/{key}` after a timeout) |
| **Inbound webhooks** | EspoCRM, Sarvam calls, WhatsApp and Telegram, each verified by its own signature or secret |
| **Mock receiving system** | The PoC stand-in, with the same contract and switchable failure modes |

```bash
curl -s -X POST "$BASE/cases" -H "X-Api-Key: $CASE_API_KEY" -H "Content-Type: application/json" -d '{
  "crm_ref": "LEAD-10293", "application_no": "SBI-LN-2026-0042", "product_id": "sample_personal_loan",
  "customer": {"name": "Ravi Kumar Sharma", "phone": "9800000001", "email": "ravi.sharma@example.com"},
  "profile": {"employment_type": "salaried"}}'
# 201 {"urid": "VRM261201-...", "link": {"web": "https://.../chat?t=...", ...}, "outstanding": [...], "created": true}
curl -s "$BASE/cases/VRM261201-..." -H "X-Api-Key: $CASE_API_KEY"
```

A test keeps the docs honest: the documented case status and delivery package must have exactly the fields the code
returns.

### One loan, one chat link, sent by email

`crm.channel_preference: [wc]` with `crm.email_link: true` (the SBI PoC):

1. **Case created:** a CRM lead (or `POST /cases`) becomes one case per loan application number. The URID is the
   communication id.
2. **One link:** the case gets one web chat link, the same every time it is shown or sent. Its expiry counts
   30 days from the case's creation. The link is written back to the lead (*Customer's chat link*) and shown in
   the console.
3. **Email:** if the lead has an email address, the customer receives the welcome, the documents still needed and
   an **Open your secure chat** button (`vrm/channels/invites.py`). The chat asks for consent and collects the documents.
4. **Any device:** the link opens the same conversation, with its history, in any browser. The link itself is the
   key: whoever has it can continue the chat. Each new browser is noted on the case timeline.
5. **Back to the chat:** a web page cannot notify anyone, so reminders and RM replies to a web chat customer also go
   by email, with the same link. STOP ends both.
6. **Failures:** if SES refuses an email (for example, the sender is not verified yet), the case carries on and the
   timeline shows why.

Email needs only sending (Amazon SES works; see *Email setup*). For real customers, `PUBLIC_BASE_URL` must be an
address they can reach (https), not the laptop's.

### WhatsApp and SMS through Karix

The customer's chat link (and the link the calling agent promises) goes to their phone on the best channel that
works, in this order:
1. **Telegram**, when they shared this number with the bot. The chat starts right there.
2. **WhatsApp**, through Karix.
3. **SMS**, through Karix.

Email always follows when there is an address. The calling agent is told the same channel (`follow_up_channel`), so
it never promises one the system will not use. Both Karix channels are send-only: the conversation happens in the
chat the link opens.

- **SMS** uses Karix's JSON API (`ver`, `key`, `messages[{dest, text, send}]`; the answer carries `ackid`, and
  failures carry negative codes). India's DLT rules mean the text must match a registered template exactly, so it is
  set in `channels.sms.link_text`. Settings: `KARIX_SMS_KEY` and `KARIX_SMS_SENDER` (the DLT sender ID). Some
  accounts also need `KARIX_SMS_URL` (pod accounts) and `KARIX_SMS_AUTH`.
- **WhatsApp** sends the approved template `channels.karix_whatsapp.link_template`, with its parameters in order.
  Settings: `KARIX_WA_TOKEN`, `KARIX_WA_SENDER` and optionally `KARIX_WA_WEBHOOK_ID`. Karix publishes its WhatsApp
  API only to account holders, so the request follows its usual shape, kept in `KarixWhatsApp.payload()`: confirm it
  against your Karix documentation.
- **Results** go on the case timeline and into the New case result. Live services shows both channels.

### Live services (Configuration > Channels)

**Live services** shows whether each outside service actually works right now, by making the smallest real request
(`vrm/console/health.py`):

| Service | How it is checked |
|---|---|
| AI (OpenAI Agents SDK) | A tiny reply. Shows *No credits*, *key rejected* or *rate limited* as such. |
| Sarvam speech | A one-word translation, which shows the credit state. |
| Sarvam calling agent | A read-only request to its call log. A call itself is proven only by placing one. |
| Telegram | `getMe` |
| Email (SES) | An SMTP login, plus whether the last real email was refused (e.g. sender not verified). |
| CRM | Reads the API user. |

Results are cached for 5 minutes, and **Check now** refreshes them. The Agent builder also shows the AI status,
because reading a policy PDF needs it.

### Agent builder: policy PDF → copilot → agent file

Configuration now has three tabs: **Agent builder**, **Channels** (read from `.env` and the config file) and
**Users**. Products, documents and questions are no longer edited by hand: they come from policies.

1. **Read a policy:** upload the PDF. It is read into products, applicant questions, documents and information, each
   with its page and quote (below). The review shows every issue to decide on.
2. **Design the agent with the copilot:** pick the policy (or the active configuration) and answer 13 short questions:
   - chat or calling agent, and the products it handles
   - its name, who it talks to, and the main outcome of a conversation
   - starting language and tone, and whether to keep turns short
   - whether to confirm it has the right person
   - when to hand over, what it must never do, and how persistent to be
   - anything else it must know (optional)

   Every question has a suggested answer (★) based on the policy. The agent file updates live beside the chat.
3. **Save the agent:** the Markdown is saved to `config/agents/<name>-<kind>-<id>.md` and listed in the builder,
   ready to download.
   - **Chat agent:** the file is the specification of the flow the Virtual RM runs from the published configuration.
   - **Calling agent:** the file is the prompt to paste into the Sarvam agent, with its variables (like
     `config/voice/sbi_ram_agent.md`).

The interview needs no AI model; the policy reading does. The application form of the active configuration can
still be edited from the builder (link on its first page).

### Building the configuration from a policy PDF

Console > Configuration > **Policies → configuration** (API: `/api/policies`, console key):

1. **Upload** a policy or SOP PDF covering any number of products or programs. Its text is extracted page by page.
2. **Read**: the AI returns, per product, who can apply, the applicant facts that change the checklist (asked in chat
   only if the CRM did not send them), the information to collect, and the documents required, with the conditions
   under which each applies. It must cite a page and a verbatim quote for every item.
3. **Check**, in plain code, not by the AI:
   - every quote is looked up in the PDF's own text
   - documents the reader cannot classify, fields it cannot extract, conditions on facts that are never asked,
     and broken patterns are all flagged
   - vague wording and contradictions the AI reports become issues
   - unsupported documents are left out of the configuration rather than forced into a wrong type
4. **Review**: the generated configuration, and a simulation of every applicant type showing what each would be
   asked for. The reviewer can edit the configuration (it is re-checked) and records a decision on each issue.
5. **Approve & publish**: this stays blocked while any blocking issue is open, and the approver must be someone
   other than the uploader, anyone who edited the draft and anyone who decided its issues. A draft cannot change the
   receiving system (`destination`: where packages go and which secret goes with them). Publishing writes an immutable `config/published/<version>.yaml` with the approval record on top,
   and makes it active for new cases. Cases in progress keep the version they started on. The server restarts
   on the last published version.

`python scripts/make_sample_policy.py` writes a synthetic three-product SOP (`config/policies/sample_lending_programs.pdf`)
with deliberate traps:

- a vague "recent" requirement
- an age limit that differs between a section and the annex
- documents the reader cannot classify yet

Not yet covered:

- scanned PDFs (no text layer, so OCR is needed)
- document types beyond the reader's current list

**Adding a customer by hand:** Cases > **+ New case** in the console takes a name, mobile, email, loan application
number, product and the applicant facts already known. It creates the case, emails the welcome and chat link
(or shows why the email was not sent), and shows the links to copy. The same loan number again opens the
existing case (API: `POST /api/cases`, console key).

**Telegram:** lists show as bullets and question numbers in italics. `/status` shows the same steps and documents as
the web chat's panel, `/help` explains how it works, and the bot's menu lists both.

**New case → Telegram automatically.** A Telegram bot cannot message a phone number first. So a customer links
their number once: they open the bot, send `/start` and tap **📱 Share my phone number**. Telegram confirms it is
their own number, and any open application for that number is found and started in the chat. After that, every new
case for that number (created in the console, by a CRM lead or through the case API) sends the welcome and consent
question on Telegram straight away. If that chat already has another open application, the customer is told about
the new one there, with its chat link. Customers who have not shared their number get the email (or, later,
SMS/WhatsApp) link instead.

### Who talks to whom: customer, RM, Virtual RM and other bots

| | to a person | to a bot |
|---|---|---|
| **from a person** | **RM ↔ customer.** In the console, *Take over chat* gives the RM the conversation. The customer is told "Asha from SBI Securities has joined this chat", and the web chat header shows who they are talking with. The customer's messages go to the RM (the console, and RM chats on Telegram or WhatsApp). The RM's replies go out signed with their name. The Virtual RM still checks documents, but it does not reply or send reminders until *Hand back to Virtual RM*, when it carries on where it was. A colleague can take over from another RM, and STOP still works. | **Customer → Virtual RM.** The usual conversation, on any channel. |
| **from a bot** | **Virtual RM → customer and RM.** Welcome, reminders and calls go to the customer. Every handoff to the RM carries a **brief**: who, product and loan number, documents in and still needed, points to review, and the customer's last words with the channel. The brief is in the alert and on the case page. | **Bot ↔ Virtual RM.** Another bot speaks for the customer through the agent API (`vrm/channels/bot_api.py`), and the Virtual RM in turn drives the Sarvam calling agent. |

**The agent API (bot to bot).** Set `AGENT_KEYS=name:key,...` (keys of at least 16 characters). A bot platform, such as the lender's app assistant, a partner's chatbot or a customer's AI assistant, opens a conversation with the application's link token (`link.token` from `POST /cases`, or the `t=` of the chat link) and `Authorization: Bearer <key>`:

- `POST /agents/v1/conversations` opens or resumes the conversation.
- `POST .../messages` sends a message; the reply comes back at once.
- `POST .../choices` presses one of the offered buttons.
- `POST .../documents` sends a document; the check comes back at once.
- `GET .../messages?after=n` returns reminders and the RM's replies.

A bot's messages join the application's one history, marked "via a bot". Consent answered by a bot is recorded as such. The RM can take over a bot's conversation like any other.

Bots answering bots can loop, so there are three guards:
- An echo of the Virtual RM's last message is ignored (409).
- The same message three times in a row pauses the bot and brings in the RM (429).
- At most 20 messages a minute (429).

### A2A: any standard agent can speak for a customer

The Virtual RM is an [A2A](https://a2a-protocol.org/latest/specification/) 1.0 agent (JSON-RPC binding,
`vrm/channels/a2a.py`), switched on with the same `AGENT_KEYS` as the agent API:
- **`GET /.well-known/agent-card.json`** is the Agent Card: its name, three skills (collect loan documents, answer
  questions about them, application status), the endpoint, and Bearer authentication.
- **`POST /a2a/v1`** takes `SendMessage`, `GetTask`, `ListTasks` and `CancelTask`, with `A2A-Version: 1.0`.

How a loan application maps onto A2A:
- **One task per application.** Its `contextId` is the URID and its id is `task-<URID>`.
- **The first message carries the application's link token:** as `metadata.applicationToken`, in a data part
  `{"applicationToken": ...}`, or as the customer's chat link pasted in the text. Later messages continue the task
  by its `taskId`.
- **Task state follows the application:**
  - `TASK_STATE_INPUT_REQUIRED` while waiting for the customer, including when an RM has taken over (the task's
    `metadata.withPerson` names the RM);
  - `TASK_STATE_WORKING` once every document is in and the lender is processing;
  - `TASK_STATE_COMPLETED` when delivered or complete;
  - `TASK_STATE_CANCELED` when closed.
- **Replies:** `status.message` holds what the Virtual RM said since the customer's last message, with any buttons as
  a data part `{"options": [...]}`. Answer one with `{"data": {"choice": value}}`, or in words.
- **History and checklist:** the history is the conversation, and the `application-status` artifact is the checklist
  the customer's chat shows.
- **Documents** are file parts with inline bytes (`raw`, base64) and a PDF, JPEG, PNG or WEBP `mediaType`. Parts that
  only give a `url` are refused (`ContentTypeNotSupportedError`), because the server never fetches addresses it is
  handed.
- **After an application is finished,** its task takes no more messages (`UnsupportedOperationError`). A message
  with only the `contextId` still gets an answer, as a `Message`.

Deliberately not offered:
- **Streaming and push notifications.** Agents poll `GetTask` for reminders and the RM's replies.
- **Cancelling.** `TaskNotCancelableError`: an agent cannot withdraw a loan application. The customer can send STOP,
  and the RM can close the case.

**Shared protections:** the loop guards apply here too, answered as JSON-RPC error `-32000` with the reason
`RATE_LIMITED` or `IGNORED`. Another agent without the token gets `TaskNotFoundError`.

**Conformance:** `tests/test_a2a.py` uses the official `a2a-sdk` (`requirements-dev.txt`). Its client holds a whole
conversation against the server, and every card, task and message is parsed strictly with the protocol's own schema.

### One customer, one application, one context

A loan application keeps a single context across channels. The history, documents, answers and progress are all
shared. The first channel the customer opens their link on becomes the case's address. Opening the same link on
another channel (Telegram after the web chat, a second browser) links that channel to the same case. It does not
start a new one or get refused.

- **Replies** go back on the channel the customer wrote from.
- **Reminders and RM replies** go where the **channel picker** says (`vrm/channels/picker.py`). By default that is the
  channel the customer used last. After reminders there go unanswered, it tries the next channel the application is
  open on. With an AI model (`channels.style.llm_picker`), the model may choose instead, but only one of those
  channels. Each choice and its reason goes on the case timeline: "Reminder sent on Telegram: no reply to 1 reminder
  on WhatsApp, so trying Telegram".
- **The web chat** shows the whole history, including messages exchanged on Telegram.
- **Telegram `/start`** on a linked chat carries on the application instead of restarting it.
- **The console** lists the channels each application has used.

### Same content, said the way each channel needs

The Virtual RM writes one message, which is what the web chat shows and the RM sees. Before sending, it is shaped for
the channel it goes to (`vrm/channels/style.py`, settings under `channels.style`):

| Channel | Form |
| --- | --- |
| web chat, email | as written (email adds its own greeting and footer) |
| Telegram | formatted when sent: bullets, italic question numbers |
| WhatsApp | `•` bullets, `_Question 2 of 5_`, short lines |
| SMS | one short paragraph, lists run into a sentence, trimmed to `limits.sms` with the link kept |
| voice (spoken replies, voice mode) | short spoken sentences; no links, symbols or list marks; "The link is in your chat." |

When an AI model is available, longer messages (`min_length`) for the channels in `llm_rewrite` are also rephrased by
it, for example shortened for WhatsApp. Every rewrite is checked: if it drops any link, reference number, amount or
date from the original, or runs past the channel's limit, the rule-based form is sent instead. If the model fails
(for example, it has no credits), it is not asked again for ten minutes, so messages are never held up.

### Questions around the documents

Customers ask more than "where do I upload". Questions like these are answered from the product's own configuration,
so the answers are right even with no AI model (`vrm/core/doc_guide.py`):

- "Why do you need my PAN?"
- "Which format?"
- "How many months of statement?"
- "What should the salary slip show?"
- "Is my data safe?"
- "What is still pending?"
- "What happens next?"

Each document can carry `why:` and `alternatives:` in the configuration. Without them, sensible defaults per document
type are used. "I don't have a salary slip" gets the alternatives the policy accepts. When nothing else is accepted,
the RM is brought in: only a person can make that call. Every other question goes to the AI with this guide in its
context, so its answers match. A question asked in place of a form answer is answered, then the question is asked
again.

### Dynamic application forms

A product's `form_fields` are the information to collect. Each applicant is asked only what applies to them and
what the application does not already know.

- **Fields follow answers:** `when: {employment_type: salaried}` shows a field only to matching applicants, the
  same way conditional documents work. Policy PDFs produce these conditions too, and a condition on a fact that is
  never asked blocks publication.
- **Known values are not asked:** the CRM (email, phone, loan number) and the chat (name, applicant facts) fill
  fields in, and so do accepted documents (`verify_against`, e.g. PAN number and date of birth from the PAN card).
  A field that a pending document will answer waits for that document, and is asked only if the document leaves
  it out. `ask_if_known: true` asks anyway, pre-filled on the form page.
- **Asked in the chat:** with `form_mode: chat` (the SBI PoC), the Virtual RM asks the questions one at a time, on
  any channel and by voice. Buttons are shown for choices and for consent. It understands answers like "5 lakh",
  "12/04/1990" and "24 months", and checks every answer with the same rules as the form page. If the customer asks
  a question instead of answering, it answers, then asks again. `form_mode: page` sends the A2UI form link and
  shows only the fields still needed.
- **Edited in the console:** Configuration > Forms has, per product:
  - **Fields:** add, remove and reorder fields; set who sees each one, which document field can fill it in, and
    its chat wording.
  - **Preview:** shows each applicant type the exact questions they will be asked.
  - **Approval:** *Submit for approval* creates a draft. Someone other than the editor must approve and publish it
    on the review page. Cases already in progress keep their version.

### Web chat widget: the chat on any website (`/widget.js`)

The same web chat can sit on a lender's own site as a chat button that opens a panel. Adding it takes one script tag:

```html
<script src="https://<virtual-rm-host>/widget.js" async></script>
```

| Attribute | What it does |
| --- | --- |
| *(none)* | A public page: a new chat, and the visitor picks a product |
| `data-token="<link token>"` | A logged-in portal: opens this customer's own application (`link.token` from `POST /cases`) |
| `data-label="Talk to your RM"` | The button's words (default: Chat with us) |
| `data-position="left"` | The corner (default: right) |
| `data-open="true"` | Opens the panel when the page loads |

The page can also call `VirtualRM.open()`, `VirtualRM.close()` and `VirtualRM.toggle()`. Try it at `/widget/demo`, a
sample host page that also takes `?t=<token>`.

How it works:
- **An iframe.** The chat runs in an iframe from the Virtual RM's own address (`/chat?embed=1`), so the site's styles
  cannot touch it and the site cannot read it.
- **No cookie needed.** Browsers do not send the chat's `SameSite=Strict` cookie inside a frame on another site. So
  the embedded chat gets its signed session in the session reply, keeps it in the frame's own storage, and sends it
  as `X-VRM-Session`. The plain page keeps using its HttpOnly cookie alone.
- **Only listed sites.** `WIDGET_ORIGINS` (comma-separated, for example `https://www.lender.example`) lists the sites
  allowed to show the chat in a frame. It is enforced by the browser through
  `Content-Security-Policy: frame-ancestors`. Unset, only this server's own pages can, such as the demo.
- **Notices.** A new reply while the panel is closed puts a dot on the button. Voice notes, voice mode and spoken
  replies work in the panel, and on a phone the panel fills the screen.

### Web chat: text, voice and documents (`/chat`)

A ChatGPT-style page served by the Virtual RM, on whenever `FORM_SECRET` is set.

- **Opening it:** `/chat?t=<token>` opens a customer's case through the same signed link as Telegram, and binds once.
  `/chat` on its own starts a new conversation. Every case link has a `web` form; the CRM write-back uses it when
  there is no Telegram bot.
- **Text:** typed messages, plus buttons for each question the case is waiting on.
- **Documents:** 📎 sends a photo or PDF (up to 10 MB) through the same validation as every other channel.
- **Voice in:** 🎤 records in the browser (16 kHz WAV, up to a minute). The server transcribes it with Sarvam
  speech-to-text (`saaras:v4`, translate mode), so the Virtual RM receives English plus the detected language.
  Names stay in Latin script for PAN matching. The RM sees the message marked 🎤.
- **Voice out:** 🔊 on any reply speaks it with Sarvam text-to-speech (`bulbul:v3`) in the customer's language.
  The reply is translated from English with `mayura:v1` first, and links are never read aloud. After a voice note,
  the replies play automatically; "Read aloud" plays every reply.
- **Voice mode:** 🎧 opens a hands-free conversation. It listens, sends when the customer pauses (1.3 s of
  silence, at most 30 s), speaks the replies, then listens again. Tap the orb to interrupt a reply or to send now.
  Escape or *End voice mode* closes it.
- **Telegram voice notes** go through the same Sarvam speech-to-text and reach the Virtual RM as text marked 🎤.
- **Progress panel:** a left panel (a 📋 drawer on phones) shows the application's steps and every document's
  status: pending, received, being checked, more months needed, or send again with the reason. Pending documents
  have an Upload button.
- **Readable messages:** "- " lines show as bullet lists, "Question 2 of 4" as a small label above the question,
  and a time marker appears when a conversation resumes. The welcome and the consent question are separate
  messages. Speaker buttons show on hover. Documents can be dragged onto the chat, and an "uploading" bubble
  shows straight away.
- **Security:** the session is an HttpOnly, SameSite=Strict cookie with an HMAC. API calls need an `X-VRM-Chat`
  header. The speak endpoint only voices messages from the customer's own conversation.

Voice needs `SARVAM_SPEECH_API_KEY` with credits; `SARVAM_TTS_SPEAKER` optionally picks the voice. Without credits the
page tells the customer that voice is unavailable and that they can type instead.

## Tests

```bash
pip install -r requirements-dev.txt   # pytest, and the official A2A SDK for the A2A conformance tests
pytest -q
```

231 tests, no network. They stub the AI, the Meta Graph API, SMTP and Sarvam, and cover:
- the document flow and rules
- WhatsApp signatures, buttons, uploads, de-duplication, 24-hour templates and RM commands
- email threading, attachments and loop protection
- A2UI form generation, validation, submission and cross-checks
- knowledge-base scoping
- CRM outreach: webhook signatures, first-contact templates, the 24-hour window before a reply, repeat leads
- voice calls: the call request, call results (forged, repeated, unanswered), calling hours, fallback to writing,
  calls on Telegram and web cases, the message after a call, and results read from Sarvam analytics
- the welcome template (application number, document list, unknown placeholders) from the case API and the CRM
- the CRM status: the Lead follows the case from link to delivery, the RM-review reason, catching up after an
  outage, a refused delivery, and references the CRM does not have
- document questions: "is a passbook ok instead?" answered with what is accepted (and why, if asked), not escalated;
  "I don't have it" still brings in the RM
- Amazon SES: SMTP login separate from the sender address, and send-only without a mailbox
- console accounts: salted password hashes, first-admin setup with the console key, sessions and their expiry,
  the CSRF header, lockout after wrong passwords, admin-only user management, approvals by the signed-in user
- one context across channels: a second channel joins the same case, shared history and documents, replies on the
  channel used, reminders to the channel used last, /start never restarts an application
- dynamic forms: fields by applicant type, known values skipped (CRM, chat, documents), questions in chat with
  parsing and validation, fields asked after the documents when a document did not give them, console edits
  approved by someone else and published, conditions from policy PDFs checked
- one loan, one chat: dedupe by loan number, an unchanging link, the welcome and link by email (and SES refusals),
  the same link opening the same chat in another browser, reminders and RM replies by email, STOP
- the PoC case spine: case API and URIDs, pinned config, salaried vs self-employed checklists, link binding
  and consent, webhook repeats, opt-out, and delivery (acknowledged, retried, reconciled, refused, no ack)
- the AI agents (OpenAI Agents SDK, with its scripted test model): what each agent is sent, structured outputs,
  settings, tracing off by default
- voice on Sarvam or OpenAI: the configuration's choice, OpenAI speech (transcription, translation, speech, cache),
  OpenAI calls (one script for both providers, signed incoming-call webhooks, matching the case by header or
  caller number, the outcome tool, unanswered outbound calls, what the console says is missing)
- integrated follow-ups: reminders and RM messages for web chat customers and unopened links reach the phone
  (WhatsApp, else SMS) and the inbox; Karix notice templates
- the store: one SQLite connection used by many threads at once (the console's worker threads and the background loops)
- the web chat widget: the embedded session kept in a header (no cookie), forged sessions refused, framing limited to
  the listed sites, the widget script and demo page
- web chat: sessions and link binding, text, buttons, documents, voice notes and spoken replies (own conversation only)
- Sarvam speech: the exact speech-to-text, translate and text-to-speech requests, caching and failure messages
- channel styles and picker: each channel's form, AI rewrites kept only when every fact survives, the ten-minute
  pause after an AI failure, RM alerts sent as written, reminders moving to another channel after silence, AI choices
  limited to the application's channels
- questions around the documents: why, format, months, contents, privacy, pending, next; alternatives from the
  configuration; the RM brought in when a document cannot be provided; everything else to the AI with the guide
- who talks to whom: the RM taking over (customer messages to the RM, no replies or reminders from the Virtual RM,
  documents still checked, STOP, a colleague taking over, handing back), the handoff brief, and bots speaking for
  customers (link token and agent key, shared history, documents, consent through a bot, the RM taking over a bot's
  conversation, echo, repeat and rate guards)
- A2A 1.0: the Agent Card and every task and message parsed strictly with the official SDK's schema, its client
  holding a whole conversation (link, consent, name, a document question, GetTask, ListTasks, CancelTask refused),
  inline documents, token in metadata, access and protocol errors, finished applications, the RM taking over, loop
  guards
- the integration API's OpenAPI: the key scheme, typed responses and errors, the receiving-system webhooks, and the
  documented shapes matching what the code returns
- policy construction: source checks against the PDF, unsupported items, per-product configuration,
  applicant-type simulation, and publication blocked by ambiguity, with maker-checker and version pinning

## Model and cost

All calls use `claude-opus-5-5`: document extraction at effort `medium`, chat and nudges at `low`.
- The knowledge base is sent as a cached system block, so repeat questions on a product mostly hit the cache.
- Server-side refusal fallback is on, so a false-positive decline on an ID document is retried on a fallback model instead of failing.

## Not in this POC (deliberately)

- **No official KYC or bureau checks.** NSDL, UIDAI, GST, bank-statement analysers and bureau checks are not included; they plug into `validate()`.
- **No LOS or CRM integration.** Cases live in SQLite.
- **One client per process, no admin portal.** The YAML stands in for the portal's configuration screens.
- **Files are not stored, only extracted fields.** Production needs encrypted storage, retention rules and DPDP consent records.
- **Knowledge base is whole-document.** It is sent in full up to about 100k tokens per product. Larger libraries need retrieval.
- **A2UI renderer is minimal.** It supports the components the forms use. A2UI v1.0 has no file-upload component, so documents stay in chat.
- **SMS and voice channels are not built.** The adapter pattern (`vrm/channels/dispatch.py`) is where they go.
