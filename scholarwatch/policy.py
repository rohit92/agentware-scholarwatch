"""Guardrails enforced in code. Every tool call goes through Policy before it runs.

Nothing here reads the LLM's output as permission: the model can ask for anything,
but only actions this file allows ever execute.
"""
from __future__ import annotations

import threading
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlparse

ALLOWED_HOSTS = {"export.arxiv.org", "arxiv.org", "www.arxiv.org"}


class PolicyViolation(Exception):
    """Raised when an action is not allowed. The agent logs it and moves on."""


class Killed(Exception):
    """Raised at the next checkpoint after the kill switch is pulled."""


@dataclass
class Budget:
    max_llm_calls: int = 60
    max_cost_usd: float = 0.50
    max_papers_filed: int = 6
    max_pdf_bytes: int = 25 * 1024 * 1024
    llm_calls: int = 0
    cost_usd: float = 0.0
    papers_filed: int = 0


@dataclass
class Policy:
    workspace: Path
    budget: Budget = field(default_factory=Budget)
    email_allow: tuple[str, ...] = ()
    send_enabled: bool = False
    allowed_hosts: frozenset[str] = frozenset(ALLOWED_HOSTS)
    kill_event: threading.Event = field(default_factory=threading.Event)

    def __post_init__(self):
        self.workspace = Path(self.workspace).resolve()

    # kill switch -----------------------------------------------------------
    @property
    def kill_file(self) -> Path:
        return self.workspace / "KILL"

    def killed(self) -> bool:
        if self.kill_file.exists():
            self.kill_event.set()
        return self.kill_event.is_set()

    def checkpoint(self):
        if self.killed():
            raise Killed("kill switch pulled")

    # network ---------------------------------------------------------------
    def check_url(self, url: str) -> str:
        u = urlparse(url)
        if u.scheme != "https" and not (u.scheme == "http" and u.hostname == "export.arxiv.org"):
            raise PolicyViolation(f"scheme not allowed: {u.scheme}")
        if u.hostname not in self.allowed_hosts:
            raise PolicyViolation(f"host not on allow-list: {u.hostname}")
        return url

    # filesystem ------------------------------------------------------------
    def check_write(self, path: Path) -> Path:
        p = Path(path).resolve()
        if p != self.workspace and self.workspace not in p.parents:
            raise PolicyViolation(f"write outside workspace: {p}")
        return p

    def check_delete(self, path: Path):
        raise PolicyViolation(f"deletes are disabled; use move_to_trash: {path}")

    # spend -----------------------------------------------------------------
    def charge_llm(self, cost_usd: float = 0.0):
        b = self.budget
        if b.llm_calls + 1 > b.max_llm_calls:
            raise PolicyViolation(f"LLM call cap reached ({b.max_llm_calls})")
        if b.cost_usd + cost_usd > b.max_cost_usd:
            raise PolicyViolation(f"cost cap reached (${b.max_cost_usd:.2f})")
        b.llm_calls += 1
        b.cost_usd += cost_usd

    def charge_paper(self):
        if self.budget.papers_filed + 1 > self.budget.max_papers_filed:
            raise PolicyViolation(f"paper cap reached ({self.budget.max_papers_filed})")
        self.budget.papers_filed += 1

    def check_pdf_size(self, n_bytes: int):
        if n_bytes > self.budget.max_pdf_bytes:
            raise PolicyViolation(f"PDF too large: {n_bytes} bytes")

    # email -----------------------------------------------------------------
    def check_email(self, to: str) -> str:
        if not self.send_enabled:
            raise PolicyViolation("sending disabled (run with --send to enable)")
        if to.lower() not in {a.lower() for a in self.email_allow}:
            raise PolicyViolation(f"recipient not on allow-list: {to}")
        return to
