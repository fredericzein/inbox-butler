"""Extractor: calls the MIT Parley API (see docs/parley.md).

For now it only has a ping; real extraction arrives in Milestone 2.

Smoke test:  uv run python -m butler.extractor
"""

import os

from dotenv import load_dotenv
from openai import OpenAI

PARLEY_BASE_URL = "https://parley.api.mit.edu/v1"
# Model is a setting, not a secret: override with PARLEY_MODEL in .env.
DEFAULT_MODEL = "openai/gpt-5.6-terra"


def get_client():
    load_dotenv()
    # Parley is OpenAI-compatible, so we use the official openai package pointed at Parley.
    return OpenAI(base_url=PARLEY_BASE_URL, api_key=os.environ["PARLEY_API_KEY"])


def ping(model=None):
    """Send a tiny prompt and return the model's reply text."""
    model = model or os.environ.get("PARLEY_MODEL", DEFAULT_MODEL)
    response = get_client().chat.completions.create(
        model=model,
        messages=[{"role": "user", "content": "Say hi to Inbox Butler in one short sentence."}],
        max_tokens=50,
    )
    choice = response.choices[0]
    if choice.finish_reason == "content_filter":
        return f"(blocked by content filter: {choice.message.refusal})"
    return choice.message.content


if __name__ == "__main__":
    load_dotenv()
    # The free Llama model is enough for a hello-world and costs no credits.
    print("Parley says:", ping(model="llama-4-maverick-17b"))
