# AGENT.md

## Models and providers
- `ollama` · `llama3.2:3b` (local, default for real runs, $0)
- `gemini` · `gemini-2.0-flash` via the Generative Language REST API (key in `.env`)
- `mock` · deterministic stand-in used by tests and the key-free demo

Swap with `SCHOLARWATCH_PROVIDER` or `--provider`. Model names are set in `.env`.

## What the model is asked to do (3 tasks, all JSON, schema-checked)
| Task | Input | Output schema |
|---|---|---|
| `triage` | research profile, keywords, title + abstract (untrusted) | `{"relevance": int 0-5, "reason": str}` |
| `note` | abstract + first 8 pages by page (untrusted) | `{"summary": str, "method": str, "key_numbers": [{"value", "page", "context"}]}` |
| `deadlines` | inbox file text (untrusted) | `{"deadlines": [{"what", "date": "YYYY-MM-DD"}]}` |

The model never chooses tools. The loop in `agent.py` decides what runs; the model only scores, summarises and extracts. Its output is validated, retried once, then quarantined.

## Stack
Python 3.11+ standard library (urllib, http.server, threading, concurrent.futures, tomllib, smtplib) + `pymupdf` for PDF text. No agent framework: the loop is short enough to read and audit in one sitting.
External services: arXiv API (no key; 3 s between requests per arXiv's terms), optional LLM provider, optional SMTP.

## Built with
Code was written during the event window with an AI coding assistant (Claude Code); every module is covered by the tests in `tests/`.
