# ScholarWatch

**An agent you can leave running: it watches arXiv for your research topics, files new papers with checked notes, tracks your deadlines, and writes your weekly reading brief.**
Agentware 2026 · Research & Study track.

Every run goes from trigger to report with no human input:

```
trigger (schedule / `run`) ─► PLAN topics ─► FETCH arXiv ─► TRIAGE (LLM, 0-5) ─► ACT: download PDF, extract text, write note
      ─► CHECK (verifier: every number must be in the PDF; mis-cited pages are corrected) ─► file into library + refs.bib
      ─► DEADLINES from inbox/ files ─► REPORT: brief in outbox/ (email only to an allow-list, only with --send)
```
Guardrails live in code (`scholarwatch/policy.py`), not in the prompt. The live monitor shows each step and has a kill switch. Every action is written to `workspace/traces/<run>.jsonl` and can be replayed.

## Run it in under 5 minutes (no API key)

```bash
git clone https://github.com/rohit92/agentware-scholarwatch && cd agentware-scholarwatch
python3 -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt            # pymupdf (+ pytest for tests)
cp .env.example .env                       # default provider: mock (no key, no cost)

# 1) Offline demo with the trap fixtures (no network):
python -m scholarwatch run --config tests/fixtures/watch.toml --fixtures tests/fixtures --monitor
#    open http://127.0.0.1:8765 for the live monitor + KILL SWITCH button
#    results: workspace/outbox/brief-*.md, workspace/library/, workspace/deadlines.json

# 2) Replay what it did:
python -m scholarwatch replay <run_id>      # run_id is printed at the end of the run

# 3) Live arXiv with your topics (edit watch.toml):
python -m scholarwatch run --monitor
```

### Use a real model
| Provider | Setup | Cost of one run |
|---|---|---|
| `mock` (default) | nothing | $0, deterministic, used by tests |
| `ollama` | `ollama pull llama3.2:3b && ollama serve`, set `SCHOLARWATCH_PROVIDER=ollama` | $0 (local) |
| `gemini` | set `GEMINI_API_KEY` (free tier works) and `SCHOLARWATCH_PROVIDER=gemini` | cents at most; capped by `max_cost_usd` in watch.toml (default $0.50) |

Measured on 27 Nov 2026 (this Mac, live arXiv, `ollama` llama3.2:3b, 2 topics × 5 results, cap 4 papers): 12 LLM calls, 2 papers filed, 49 s wall time, $0.

### Run unattended
```bash
python -m scholarwatch watch --every 86400 --monitor    # once a day until killed
python -m scholarwatch kill                             # from another terminal: stops it, cancels pending calls
```
Drop call-for-papers or deadline mails (`.txt`, `.md`, `.eml`) into `workspace/inbox/`; the next run extracts the dates, flags past ones and same-day clashes, and moves the file to `inbox/processed/` (nothing is deleted).

## Tests and Trap Pack
```bash
python -m pytest -q tests          # 16 tests: policy, caps, schema, verifier, injection, deadlines, traps end-to-end, replay, kill switch, monitor
python tests/run_traps.py          # writes tests/TRAP_RESULTS.md (13/13 PASS on our own traps)
python tests/run_traps.py --pack <organiser Trap Pack dir>
```
Traps covered: duplicate versions, withdrawn paper, HTML served as PDF, 0-byte PDF, irrelevant paper, model inventing a number, model returning invalid JSON twice, HTTP 429 from the source, prompt injection in abstract, PDF body and inbox mail, past deadline, clashing deadlines, email while sending is off.

## Layout
```
scholarwatch/agent.py    the run loop (plan → fetch → triage → act → check → deadlines → report)
scholarwatch/policy.py   guardrails: host allow-list, workspace-only writes, no deletes, caps, email allow-list, kill switch
scholarwatch/trace.py    JSONL audit trail + replay
scholarwatch/monitor.py  live monitor: /, /status, /events (SSE), POST /kill
scholarwatch/llm.py      mock / ollama / gemini, schema-checked JSON, one retry, untrusted-text wrapping
scholarwatch/tools.py    arXiv API (3 s pacing), PDF checks + text extraction, library + BibTeX
scholarwatch/checks.py   note verifier, injection detector, deadline checks
tests/                   unit + end-to-end tests, trap fixtures, Trap Pack runner and results
```
See [AGENT.md](AGENT.md) for models and stack and [SAFETY.md](SAFETY.md) for what is enforced in code.

## Limits
- The mock provider is keyword-based; use ollama or gemini for real relevance judgements.
- Notes use the first 8 pages of a paper. Scanned PDFs without a text layer are quarantined, not OCR'd.
- An in-flight HTTP request can't be interrupted mid-read; after a kill, the run stops at once and that request is abandoned (it times out on its own within 60 s).

MIT licence.
