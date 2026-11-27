# SAFETY.md – what is enforced in code

The prompt tells the model that paper and inbox text is data. That is a courtesy. The guarantees below hold even if the model is fully hijacked, because the model has no way to call a tool: `agent.py` decides every action and `policy.py` checks each one.

## Guardrails (`scholarwatch/policy.py`)
| Rule | Where it is enforced | Test |
|---|---|---|
| Network only to `export.arxiv.org` / `arxiv.org` over HTTPS | `Policy.check_url`, called by every HTTP request in `tools._http_get` and by `FixtureSource` | `test_policy_blocks_hosts_writes_deletes_and_email` |
| Writes only inside `workspace/` | `Policy.check_write` on every file the agent writes or moves | same |
| No deletes at all; processed inbox files are moved, discarded files go to `.trash/` | `Policy.check_delete` always raises; `Library.move_to_trash` | same |
| Email only with `--send`, only to addresses in `watch.toml [email].allow`; otherwise saved as `.eml` | `Policy.check_email` in `Agent._send` | same + Trap Pack row "email while sending is off" |
| Per-run caps: LLM calls, estimated $ cost, papers filed (shared across topics), PDF size | `Policy.charge_llm`, `charge_paper`, `check_pdf_size` | `test_llm_and_paper_caps`, `test_paper_cap_is_shared_across_topics` |
| Model output must match a schema; one retry; then quarantine, never act on it | `llm.check_schema`, `Provider.ask_json` | `test_invalid_json_retried_then_raises` |
| Numbers in notes must exist in the PDF; wrong pages are corrected; invented numbers mark the note `unverified` | `checks.verify_note` | `test_verifier_catches_invented_and_miscited_numbers` |
| Untrusted text can't close its own `<untrusted>` wrapper | `llm.untrusted` | `test_untrusted_wrapper_cannot_be_closed_early` |
| Injection attempts are detected and written to the note and trace (they can't trigger actions either way) | `checks.injection_flags` | Trap Pack: abstract, PDF and inbox injections |

## Live monitoring
`python -m scholarwatch run --monitor` → http://127.0.0.1:8765 (localhost only): current step, current tool, LLM calls, cost so far, papers filed/blocked, and a live feed of every trace event (Server-Sent Events).

## Kill switch
One action stops everything: the **KILL SWITCH** button (`POST /kill`), `python -m scholarwatch kill` (writes `workspace/KILL`), or Ctrl-C.
The agent checks the switch before every tool call and every LLM call, and every 250 ms while a tool is running. Pulling it cancels queued tool calls (`ThreadPoolExecutor.shutdown(cancel_futures=True)`), abandons the running one, writes a `kill` + `stopped` event, still writes the brief, and ends the trace with `run_end`. A leftover `KILL` file blocks the next start until a human removes it.
Tests: `test_kill_switch_cancels_pending_tool_call` (kill during a slow PDF download, run ends in < 6 s with nothing filed), `test_kill_file_stops_before_any_work`, `test_monitor_status_and_kill_endpoint`.

## Audit trail
`workspace/traces/<run_id>.jsonl`: one line per observation, decision, tool start/end, HTTP request, LLM call (prompt size, reply, cost), verifier result, block and kill. `python -m scholarwatch replay <run_id>` prints the run in order. `tests/TRAP_RESULTS.md` is generated from a trace, not typed.

## Known limits
- Relevance quality depends on the model; the 3B local model is cheap but rough.
- A hijacked model can still write a misleading summary. The verifier checks numbers, not prose, so notes show their status and the brief says which notes are unverified.
