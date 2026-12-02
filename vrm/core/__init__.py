"""The Virtual RM's brain: one case per loan application and one conversation, whatever the channel.

engine/      what the Virtual RM does (start, bind, converse, documents, questions, reminders, handoff)
store        SQLite: cases, events, documents, users
config       the client configuration (YAML): products, documents, questions, channels
llm          the AI: OpenAI Agents SDK agents, one per job
knowledge    product knowledge the AI may quote
validation   document checks: type, name match, months, expiry, eligibility
forms        application questions: in chat or as a form page (A2UI)
doc_guide    answers to questions about the documents
links        signed customer links (the same link every time for a loan)
"""
