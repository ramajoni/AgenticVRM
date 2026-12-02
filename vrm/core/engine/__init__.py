"""The Virtual RM engine: everything the Virtual RM does, whatever the channel.

Channels turn their events into calls on Engine (bind, on_text, on_choice, on_file, ...) and deliver the Outbound
messages it returns. Nothing here knows which channel it is talking through. Engine is one class, built from one
part per topic; read them in this order:

  base.py          the Engine's state, its configuration per case, and small shared helpers
  cases.py         starting a case (CRM, link, outreach), binding a link to a chat, consent, many channels
  conversation.py  a customer's message, button or file: what happens next, and answers to questions
  questions.py     who the applicant is, and the application questions (in chat or as a form)
  documents.py     checking each document, progress, and finishing the documents
  outreach.py      first contact, calls, reminders and the RM's briefing
  handoff.py       bringing in a person: escalation with a brief, takeover and hand back
"""
from vrm.core.engine.base import EngineBase, Outbound
from vrm.core.engine.cases import CasesMixin
from vrm.core.engine.conversation import ConversationMixin
from vrm.core.engine.questions import QuestionsMixin
from vrm.core.engine.documents import DocumentsMixin
from vrm.core.engine.outreach import OutreachMixin
from vrm.core.engine.handoff import HandoffMixin


class Engine(CasesMixin, ConversationMixin, QuestionsMixin, DocumentsMixin, OutreachMixin, HandoffMixin, EngineBase):
    """None"""


__all__ = ["Engine", "Outbound"]
