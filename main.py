"""Run the Virtual RM: all configured channels, nudges and forms (see server.py and .env.example)."""
import os

import uvicorn

if __name__ == "__main__":
    uvicorn.run("server:app", host=os.environ.get("HOST", "0.0.0.0"), port=int(os.environ.get("PORT", 8000)))
