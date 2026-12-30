"""One place for LLM calls, so every call has a timeout and the same model."""
import os

from dotenv import load_dotenv
from openai import OpenAI

load_dotenv()

MODEL = os.getenv("OPENROUTER_MODEL", "nvidia/nemotron-3-ultra-550b-a55b:free")
TIMEOUT_SEC = 45
MAX_RETRIES = 2

_client = None


class LLMError(RuntimeError):
    """The model could not be reached, or returned nothing."""


def complete(messages, temperature=0.0):
    global _client
    if _client is None:
        _client = OpenAI(
            api_key=os.getenv("OPENROUTER_API_KEY"),
            base_url="https://openrouter.ai/api/v1",
            timeout=TIMEOUT_SEC, max_retries=MAX_RETRIES,
        )
    try:
        response = _client.chat.completions.create(
            model=MODEL, messages=messages, temperature=temperature)
    except Exception as exc:
        raise LLMError(f"LLM call failed ({type(exc).__name__})") from exc

    # OpenRouter can return a 200 with no choices when a provider fails.
    choices = getattr(response, "choices", None)
    text = (choices[0].message.content or "").strip() if choices else ""
    if not text:
        raise LLMError("LLM returned an empty reply")
    return text
