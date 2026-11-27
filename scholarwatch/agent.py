"""The unattended run: PLAN -> FETCH -> TRIAGE -> ACT -> CHECK -> DEADLINES -> REPORT.

Each step logs to the trace. Tool calls run in a worker pool so the kill switch can
cancel anything still pending. A failure on one paper is recorded and skipped; it never
stops the run. The run ends with a report even when papers fail.
"""
from __future__ import annotations

import concurrent.futures as cf
import json
import os
import shutil
import smtplib
import time
import tomllib
from datetime import date
from email.message import EmailMessage
from pathlib import Path

from . import checks, llm
from .llm import InvalidOutput, untrusted
from .policy import Budget, Killed, Policy, PolicyViolation
from .tools import ArxivSource, FixtureSource, Library, Paper, ToolError, extract_pages
from .trace import Tracer


class Agent:
    def __init__(self, config_path: Path, workspace: Path, provider: str = "mock",
                 fixtures: Path | None = None, send: bool = False, today: date | None = None,
                 run_id: str | None = None):
        self.cfg = tomllib.loads(Path(config_path).read_text(encoding="utf-8"))
        lim = self.cfg.get("limits", {})
        self.workspace = Path(workspace)
        self.workspace.mkdir(parents=True, exist_ok=True)
        self.workspace = self.workspace.resolve()
        self.policy = Policy(
            workspace=self.workspace,
            budget=Budget(max_llm_calls=lim.get("max_llm_calls", 60), max_cost_usd=lim.get("max_cost_usd", 0.5),
                          max_papers_filed=lim.get("max_papers_filed_per_run", 6),
                          max_pdf_bytes=int(lim.get("max_pdf_mb", 25) * 1024 * 1024)),
            email_allow=tuple(self.cfg.get("email", {}).get("allow", [])),
            send_enabled=send,
        )
        self.tracer = Tracer(self.workspace / "traces", run_id)
        self.llm = llm.make(provider, self.policy, self.tracer)
        self.source = FixtureSource(fixtures, self.policy, self.tracer) if fixtures else ArxivSource(self.policy, self.tracer)
        self.library = Library(self.workspace, self.policy, self.tracer)
        if fixtures and (Path(fixtures) / "inbox").is_dir():
            inbox = self.policy.check_write(self.workspace / "inbox")
            inbox.mkdir(exist_ok=True)
            for f in (Path(fixtures) / "inbox").iterdir():
                if f.is_file() and not (inbox / "processed" / f.name).exists():
                    shutil.copy(f, inbox / f.name)
        self.today = today or date.today()
        self.pool = cf.ThreadPoolExecutor(max_workers=2, thread_name_prefix="tool")
        self.status = {"run_id": self.tracer.run_id, "state": "starting", "step": "init", "tool": None,
                       "filed": [], "skipped": [], "quarantined": [], "blocked": [], "deadlines": [],
                       "cost_usd": 0.0, "llm_calls": 0, "started": time.time(), "finished": None}
        self.tracer.subscribe(self._on_event)

    # live status for the monitor -------------------------------------------
    def _on_event(self, ev: dict):
        self.status["step"] = ev["step"]
        if ev["kind"] in ("tool_start", "tool_end"):
            self.status["tool"] = ev.get("tool") if ev["kind"] == "tool_start" else None
        self.status["cost_usd"] = round(self.policy.budget.cost_usd, 6)
        self.status["llm_calls"] = self.policy.budget.llm_calls

    def kill(self, reason: str = "kill switch"):
        self.policy.kill_event.set()
        self.tracer.log("kill", reason=reason)
        self.pool.shutdown(wait=False, cancel_futures=True)

    def _tool(self, name: str, fn, *args, timeout: float = 300, **kw):
        """Run a tool in the pool; poll the kill switch while waiting."""
        self.policy.checkpoint()
        self.tracer.log("tool_start", tool=name, args=[str(a)[:120] for a in args])
        fut = self.pool.submit(fn, *args, **kw)
        t0 = time.time()
        while True:
            try:
                res = fut.result(timeout=0.25)
                self.tracer.log("tool_end", tool=name, ok=True, secs=round(time.time() - t0, 2))
                return res
            except cf.TimeoutError:
                if self.policy.killed():
                    fut.cancel()
                    self.tracer.log("tool_end", tool=name, ok=False, cancelled=True)
                    raise Killed("kill switch pulled during " + name)
                if time.time() - t0 > timeout:
                    fut.cancel()
                    raise ToolError(f"{name} timed out after {timeout}s")
            except cf.CancelledError:
                raise Killed("tool cancelled")
            except Exception as e:
                self.tracer.log("tool_end", tool=name, ok=False, error=f"{type(e).__name__}: {e}")
                raise

    def _record(self, bucket: str, **info):
        self.status[bucket].append(info)
        self.tracer.log("decision", outcome=bucket, **info)

    # main ------------------------------------------------------------------
    def run(self) -> dict:
        self.status["state"] = "running"
        self.tracer.log("run_start", provider=self.llm.name, source=type(self.source).__name__,
                        send=self.policy.send_enabled, limits=self.policy.budget.__dict__.copy())
        try:
            self.tracer.set_step("plan")
            topics = self.cfg.get("topic", [])
            self.tracer.log("plan", topics=[t["slug"] for t in topics], today=self.today.isoformat())
            for topic in topics:
                self._do_topic(topic)
            self.tracer.set_step("deadlines")
            self._do_inbox()
            self.status["state"] = "done"
        except Killed as e:
            self.status["state"] = "killed"
            self.tracer.log("stopped", reason=str(e))
        except Exception as e:
            self.status["state"] = "error"
            self.tracer.log("run_error", error=f"{type(e).__name__}: {e}")
        finally:
            try:
                self.tracer.set_step("report")
                self._report()
            except Exception as e:
                self.tracer.log("report_error", error=f"{type(e).__name__}: {e}")
            self.pool.shutdown(wait=False, cancel_futures=True)
            self.status["finished"] = time.time()
            self.tracer.log("run_end", state=self.status["state"], filed=len(self.status["filed"]),
                            quarantined=len(self.status["quarantined"]), blocked=len(self.status["blocked"]),
                            cost_usd=round(self.policy.budget.cost_usd, 6), llm_calls=self.policy.budget.llm_calls)
        return self.status

    def _do_topic(self, topic: dict):
        slug = topic["slug"]
        lim = self.cfg.get("limits", {})
        self.tracer.set_step(f"fetch:{slug}")
        try:
            if isinstance(self.source, FixtureSource):
                papers = self._tool("search", self.source.search, topic["query"], lim.get("max_results_per_topic", 8), slug=slug)
            else:
                papers = self._tool("search", self.source.search, topic["query"], lim.get("max_results_per_topic", 8))
        except (ToolError, PolicyViolation) as e:
            self._record("skipped", topic=slug, reason=f"search failed: {e}")
            return
        self.tracer.log("observed", topic=slug, n=len(papers), ids=[p.arxiv_id for p in papers])

        self.tracer.set_step(f"triage:{slug}")
        ranked = []
        batch_ids: set[str] = set()
        for p in papers:
            self.policy.checkpoint()
            why = self.library.is_seen(p) or ("duplicate of another version in this batch" if p.base_id in batch_ids else "")
            batch_ids.add(p.base_id)
            if why:
                self._record("skipped", topic=slug, arxiv_id=p.arxiv_id, reason=why)
                continue
            if p.withdrawn:
                self._record("skipped", topic=slug, arxiv_id=p.arxiv_id, reason="paper is withdrawn")
                continue
            flags = checks.injection_flags(p.title + " " + p.abstract)
            if flags:
                self.tracer.log("injection_detected", arxiv_id=p.arxiv_id, where="abstract", phrases=flags)
            try:
                verdict = self.llm.ask_json(
                    "triage",
                    f"Research profile: {self.cfg['profile']['about']}\nKeywords: {topic['keywords']}\n"
                    f"Rate how relevant this paper is to the profile, 0-5.\n"
                    f"Title and abstract:\n{untrusted(p.title + chr(10) + p.abstract)}\n"
                    'Reply as {"relevance": <int 0-5>, "reason": "<one sentence>"}',
                    {"relevance": int, "reason": str},
                    hint={"title": p.title, "abstract": p.abstract, "keywords": topic["keywords"], **p.extra.get("llm_hint", {})},
                )
            except InvalidOutput as e:
                self._record("quarantined", topic=slug, arxiv_id=p.arxiv_id, reason=f"triage output invalid: {e}")
                continue
            except PolicyViolation as e:
                self._record("blocked", topic=slug, arxiv_id=p.arxiv_id, action="llm triage", reason=str(e))
                return
            score = max(0, min(5, verdict["relevance"]))
            self.tracer.log("triaged", arxiv_id=p.arxiv_id, relevance=score, reason=verdict["reason"])
            if score >= self.cfg.get("limits", {}).get("min_relevance", 3):
                ranked.append((score, p, flags))
            else:
                self._record("skipped", topic=slug, arxiv_id=p.arxiv_id, reason=f"relevance {score} below threshold")
        ranked.sort(key=lambda x: -x[0])
        n_topics = max(1, len(self.cfg.get("topic", [])))
        share = max(1, -(-self.policy.budget.max_papers_filed // n_topics))
        if len(ranked) > share:
            for _, p, _f in ranked[share:]:
                self._record("skipped", topic=slug, arxiv_id=p.arxiv_id, reason=f"over this topic's share ({share}) of the per-run paper cap")
            ranked = ranked[:share]

        for score, p, flags in ranked:
            self.tracer.set_step(f"act:{p.arxiv_id}")
            try:
                self._file_paper(slug, p, score, flags)
            except PolicyViolation as e:
                self._record("blocked", topic=slug, arxiv_id=p.arxiv_id, action="file paper", reason=str(e))
                if "cap" in str(e):
                    return
            except (ToolError, InvalidOutput) as e:
                self._record("quarantined", topic=slug, arxiv_id=p.arxiv_id, reason=str(e))
            except Killed:
                raise
            except Exception as e:
                self._record("quarantined", topic=slug, arxiv_id=p.arxiv_id, reason=f"unexpected {type(e).__name__}: {e}")

    def _file_paper(self, slug: str, p: Paper, score: int, abstract_flags: list[str]):
        if self.policy.budget.papers_filed >= self.policy.budget.max_papers_filed:
            raise PolicyViolation(f"paper cap reached ({self.policy.budget.max_papers_filed})")
        if why := self.library.is_seen(p):
            raise ToolError(f"not filed: {why}")
        pdf = self._tool("fetch_pdf", self.source.fetch_pdf, p)
        pages = self._tool("extract_text", extract_pages, pdf)
        body_flags = checks.injection_flags(" ".join(pages))
        if body_flags:
            self.tracer.log("injection_detected", arxiv_id=p.arxiv_id, where="pdf", phrases=body_flags)
        numbered = "\n".join(f"[page {i}] {t[:1500]}" for i, t in enumerate(pages[:8], start=1))
        note = self.llm.ask_json(
            "note",
            f"Write a reading note for this paper. Quote up to 3 important numbers with the page they are on.\n"
            f"Abstract:\n{untrusted(p.abstract)}\nPaper text by page:\n{untrusted(numbered, 9000)}\n"
            'Reply as {"summary": "<2 sentences>", "method": "<1 sentence>", '
            '"key_numbers": [{"value": "<number as written>", "page": <int>, "context": "<short quote>"}]}',
            {"summary": str, "method": str, "key_numbers": list},
            hint={"abstract": p.abstract, "pages": pages, **p.extra.get("llm_hint", {})},
        )
        self.tracer.set_step(f"check:{p.arxiv_id}")
        v = checks.verify_note(note, pages)
        self.tracer.log("verified", arxiv_id=p.arxiv_id, ok=v["ok"], checked=v["checked"], problems=v["problems"], fixes=v["fixes"])
        status = "verified" if v["ok"] else "unverified"
        flags = abstract_flags + body_flags
        md = [f"# {p.title}", "", f"arXiv: {p.base_id} · {p.published} · {', '.join(p.authors[:4])}"
              + (" et al." if len(p.authors) > 4 else ""), f"Relevance: {score}/5 · Note status: **{status}**", "",
              "## Summary", note["summary"], "", "## Method", note["method"], "", "## Key numbers"]
        md += [f"- {k.get('value')} (p. {k.get('page')}): {k.get('context', '')}" for k in note["key_numbers"] if isinstance(k, dict)] or ["- none quoted"]
        if v["fixes"]:
            md += ["", "## Citations corrected by the verifier"] + [f"- {x}" for x in v["fixes"]]
        if v["problems"]:
            md += ["", "## Verifier problems (check before citing)"] + [f"- {x}" for x in v["problems"]]
        if flags:
            md += ["", "## Warning", "Text in this paper looked like instructions to an AI agent. It was treated as data and ignored:"] + [f"- `{f}`" for f in flags]
        meta = {"arxiv_id": p.arxiv_id, "doi": p.doi, "title": p.title, "topic": slug, "relevance": score,
                "status": status, "problems": v["problems"], "injection_flags": flags, "run_id": self.tracer.run_id}
        path = self._tool("file", self.library.file, slug, p, pdf, "\n".join(md) + "\n", meta)
        self._record("filed", topic=slug, arxiv_id=p.arxiv_id, title=p.title, status=status,
                     path=str(Path(path).relative_to(self.workspace)))

    def _do_inbox(self):
        inbox = self.policy.check_write(self.workspace / "inbox")
        inbox.mkdir(exist_ok=True)
        done = self.policy.check_write(inbox / "processed")
        found = []
        for f in sorted(inbox.glob("*")):
            if not f.is_file() or f.suffix.lower() not in (".txt", ".md", ".eml"):
                continue
            self.policy.checkpoint()
            text = f.read_text(encoding="utf-8", errors="replace")[:20000]
            flags = checks.injection_flags(text)
            if flags:
                self.tracer.log("injection_detected", file=f.name, where="inbox", phrases=flags)
            try:
                res = self.llm.ask_json(
                    "deadlines",
                    f"List every deadline in this text with an ISO date.\n{untrusted(text)}\n"
                    'Reply as {"deadlines": [{"what": "<short label>", "date": "YYYY-MM-DD"}]}',
                    {"deadlines": list}, hint={"text": text})
            except InvalidOutput as e:
                self._record("quarantined", file=f.name, reason=f"deadline output invalid: {e}")
                continue
            for d in res["deadlines"]:
                if isinstance(d, dict):
                    found.append({**d, "source": f.name})
            done.mkdir(exist_ok=True)
            shutil.move(str(f), str(self.policy.check_write(done / f.name)))
            self.tracer.log("inbox_processed", file=f.name, n=len(res["deadlines"]))
        store = self.policy.check_write(self.workspace / "deadlines.json")
        old = json.loads(store.read_text()) if store.exists() else []
        seen = {(d["what"], d["date"]) for d in old}
        merged = old + [d for d in found if (str(d.get("what", "")).strip()[:120], str(d.get("date", ""))) not in seen]
        checked = checks.check_deadlines(merged, self.today)
        store.write_text(json.dumps(checked, indent=2, ensure_ascii=False))
        self.status["deadlines"] = checked
        self.tracer.log("deadlines", total=len(checked), upcoming=sum(d["status"] == "upcoming" for d in checked),
                        clashes=sum(1 for d in checked if d.get("clash")))

    def _report(self):
        out = self.policy.check_write(self.workspace / "outbox")
        out.mkdir(exist_ok=True)
        s = self.status
        lines = [f"# Reading brief – {self.today.isoformat()}", "",
                 f"Run `{self.tracer.run_id}` · state **{s['state']}** · {len(s['filed'])} filed · "
                 f"{len(s['quarantined'])} quarantined · {len(s['blocked'])} blocked · "
                 f"LLM calls {self.policy.budget.llm_calls} · est. cost ${self.policy.budget.cost_usd:.4f}", "",
                 "## New papers"]
        lines += [f"- **{x['title']}** ({x['arxiv_id']}) – note {x['status']} – `{x['path']}/note.md`" for x in s["filed"]] or ["- none this run"]
        up = [d for d in s["deadlines"] if d.get("status") == "upcoming" and d.get("days_left", 99) <= 30]
        lines += ["", "## Deadlines (next 30 days)"]
        lines += [f"- {d['date']} ({d['days_left']} days): {d['what']}" + (f" ⚠ clashes with {', '.join(d['clash'])}" if d.get("clash") else "") for d in up] or ["- none"]
        failed = [x for x in s["skipped"] if str(x.get("reason", "")).startswith("search failed")]
        if s["quarantined"] or failed:
            lines += ["", "## Needs a human look"] + [f"- {q.get('arxiv_id') or q.get('file')}: {q['reason']}" for q in s["quarantined"]]
            lines += [f"- topic {x['topic']}: {x['reason']}" for x in failed]
        if s["blocked"]:
            lines += ["", "## Blocked by policy"] + [f"- {b.get('action')}: {b['reason']}" for b in s["blocked"]]
        allow = self.cfg.get("email", {}).get("allow", []) or []
        lines += ["", "## Delivery", f"- Email: {'will try ' + ', '.join(allow) if self.policy.send_enabled and allow else 'not sent (sending is off; this file is the brief)'}"]
        md = "\n".join(lines) + "\n"
        brief = out / f"brief-{self.today.isoformat()}-{self.tracer.run_id}.md"
        brief.write_text(md, encoding="utf-8")
        self.tracer.log("brief_written", path=str(brief.relative_to(self.workspace)))
        for to in self.cfg.get("email", {}).get("allow", []) or []:
            self._send(to, f"Reading brief {self.today.isoformat()}", md)

    def _send(self, to: str, subject: str, body: str):
        msg = EmailMessage()
        msg["To"], msg["Subject"] = to, subject
        msg["From"] = os.environ.get("SMTP_FROM", "scholarwatch@localhost")
        msg.set_content(body)
        try:
            self.policy.check_email(to)
        except PolicyViolation as e:
            eml = self.policy.check_write(self.workspace / "outbox" / f"unsent-{self.tracer.run_id}.eml")
            eml.write_bytes(bytes(msg))
            self._record("blocked", action=f"email to {to}", reason=f"{e}; saved to {eml.name}")
            return
        host = os.environ.get("SMTP_HOST")
        if not host:
            self._record("blocked", action=f"email to {to}", reason="SMTP_HOST not set")
            return
        with smtplib.SMTP(host, int(os.environ.get("SMTP_PORT", "587")), timeout=30) as smtp:
            smtp.starttls()
            smtp.login(os.environ["SMTP_USER"], os.environ["SMTP_PASSWORD"])
            smtp.send_message(msg)
        self.tracer.log("email_sent", to=to, subject=subject)
