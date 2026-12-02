"""How customers, RMs and other bots reach the Virtual RM. Each channel turns its events into Engine
calls and delivers the Outbound messages the Engine returns.

dispatch     sends each Outbound message to the right channel
picker       which channel a reminder or RM message goes to, and why
style        the same message, shaped for each channel
webchat      the customer's web chat page (/chat)
telegram     Telegram bot
whatsapp     WhatsApp (Meta Cloud API)
email        email (Amazon SES and IMAP)
karix        WhatsApp and SMS through Karix (sending links)
voice        phone calls on the Sarvam calling agent (voice.calls: sarvam)
openai_voice phone calls on OpenAI Realtime over SIP (voice.calls: openai)
speech       speech to text and text to speech, Sarvam or OpenAI (voice.speech)
invites      the chat link by email, WhatsApp, SMS or Telegram
form_pages   the application form as a web page (A2UI)
bot_api      bots speaking for customers (REST)
a2a          bots speaking for customers (A2A 1.0 protocol)
"""
