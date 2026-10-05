# Parley API — how we call it

Summary of MIT's Parley API docs, trimmed to what Inbox Butler needs.
Full docs: https://parley-docs.mit.edu (MIT login). Keys: https://platform.parley.mit.edu → My Keys.
Support: parley-support@mit.edu

## Data rule
Parley is approved for **low and medium-risk** MIT data only. No high-risk data
(SSNs, health, financial account numbers, etc.).

## Basics
- **OpenAI-compatible**: use the official `openai` Python package and point it at Parley.
- **Base URL:** `https://parley.api.mit.edu/v1`
- **Endpoint:** `POST /chat/completions`
- **Auth header:** `Authorization: Bearer <PARLEY_API_KEY>` (key format `sk-parley-v1-...`,
  stored in `.env` as `PARLEY_API_KEY`, never in code)
- **List models:** `GET /models`
- **Credits:** monthly allowance, resets at the start of each month (no rollover).
  Each response has an `x-parley-v1-cost` header with the cost in USD.

## Python example
```python
import os
from dotenv import load_dotenv
from openai import OpenAI

load_dotenv()
client = OpenAI(
    base_url="https://parley.api.mit.edu/v1",
    api_key=os.environ["PARLEY_API_KEY"],
)

response = client.chat.completions.create(
    model="openai/gpt-5.6-terra",
    messages=[
        {"role": "system", "content": "You extract to-dos from email."},
        {"role": "user", "content": "..."},
    ],
    response_format={"type": "json_object"},
)
choice = response.choices[0]
print(choice.message.content)
```

## Getting strict JSON
`response_format` takes either:
- `{"type": "json_object"}`: any valid JSON
- `{"type": "json_schema", "json_schema": {"name": "...", "schema": {...}, "strict": true}}`:
  JSON that matches a schema

**Important:** OpenAI and Gemini models enforce this natively, so the output really is JSON.
For **Claude** models it is best-effort only: Parley just adds a "reply with JSON" instruction.
→ For the extractor, prefer an OpenAI or Gemini model with `json_schema`, and **always validate
the JSON in our code anyway** (retry once, then skip and log, as PLAN.md says).

## Models (ID to use as `model`)
| Model | Notes |
|---|---|
| `openai/gpt-5.6-terra` | Balanced everyday tier. **Suggested default for extraction.** |
| `openai/gpt-6-luna` | Cheap and fast; good to try if Terra is overkill |
| `openai/gpt-6-sol` | Stronger flagship, costs more |
| `google/gemini-3.8-flash` | Newest Gemini Flash, native JSON schema support |
| `claude-sonnet-5-5`, `claude-haiku-4-5` | Good models, but JSON mode is best-effort only |
| `llama-4-maverick-17b` | Free (monthly allowance); fine for "hello world" tests |

Bare and prefixed IDs both work (`gpt-5.6-terra` = `openai/gpt-5.6-terra`).
We'll keep the model name in a setting (e.g. `PARLEY_MODEL` in `.env`, not a secret) so it's easy to swap.

## Things to handle in code
- **Content filter:** a flagged request is *not* an HTTP error. You get a normal 200 with
  `finish_reason == "content_filter"`, `message.content == None` and a `message.refusal` string.
  Check for this and treat it like a failed extraction for that email (log the email ID only).
- **Truncation:** `finish_reason == "length"` means the output was cut off. Raise `max_tokens`.
- **Retries:** Parley already retries transient provider errors; we only retry once on bad JSON.
- **Newer Claude models** (Opus 5.5, Sonnet 5.5) always "think" and ignore `temperature`. They
  use more tokens, which is another reason not to use them for this simple extraction.
