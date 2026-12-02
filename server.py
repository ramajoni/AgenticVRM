"""The Ajoni Virtual RM server: every channel, the console and the integration API in one process.

    python main.py                        (or: uvicorn server:app --host 0.0.0.0 --port 8000)

What starts depends on the environment (see .env.example). How the parts fit together: vrm/app.py.
"""
import logging

from vrm.app import create_app, VirtualRM

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
logging.getLogger("httpx").setLevel(logging.WARNING)  # httpx logs bot tokens in URLs at INFO

rm = VirtualRM.from_env()  # every part of the server: rm.engine, rm.dispatcher, rm.webchat, rm.telegram, ...
app = create_app(rm)
