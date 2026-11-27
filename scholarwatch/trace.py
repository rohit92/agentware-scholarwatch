"""Audit trail: one JSONL file per run. Every observation, decision, tool call and result.

Listeners (the live monitor) get each event as it is written.
"""
from __future__ import annotations

import json
import threading
import time
import uuid
from pathlib import Path
from typing import Callable

MAX_FIELD = 2000


def _clip(v):
    if isinstance(v, str) and len(v) > MAX_FIELD:
        return v[:MAX_FIELD] + f"... [{len(v) - MAX_FIELD} chars clipped]"
    if isinstance(v, dict):
        return {k: _clip(x) for k, x in v.items()}
    if isinstance(v, list):
        return [_clip(x) for x in v[:200]]
    return v


class Tracer:
    def __init__(self, trace_dir: Path, run_id: str | None = None):
        self.run_id = run_id or time.strftime("%Y%m%d-%H%M%S-") + uuid.uuid4().hex[:6]
        self.path = Path(trace_dir) / f"{self.run_id}.jsonl"
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._listeners: list[Callable[[dict], None]] = []
        self.step = "init"
        self.events = 0

    def subscribe(self, fn: Callable[[dict], None]):
        self._listeners.append(fn)

    def log(self, kind: str, **data) -> dict:
        ev = {"t": round(time.time(), 3), "run": self.run_id, "step": self.step, "kind": kind, **{k: _clip(v) for k, v in data.items()}}
        with self._lock:
            with self.path.open("a", encoding="utf-8") as f:
                f.write(json.dumps(ev, ensure_ascii=False) + "\n")
            self.events += 1
        for fn in list(self._listeners):
            try:
                fn(ev)
            except Exception:
                pass
        return ev

    def set_step(self, step: str):
        self.step = step
        self.log("step", name=step)


def load(path: Path) -> list[dict]:
    return [json.loads(line) for line in Path(path).read_text(encoding="utf-8").splitlines() if line.strip()]


def replay(path: Path) -> str:
    """Human-readable reconstruction of a run, in order."""
    out = []
    t0 = None
    for ev in load(path):
        t0 = t0 or ev["t"]
        dt = ev["t"] - t0
        kind = ev["kind"]
        rest = {k: v for k, v in ev.items() if k not in ("t", "run", "step", "kind")}
        if kind == "step":
            out.append(f"\n[{dt:7.2f}s] == {rest['name'].upper()} ==")
        else:
            body = ", ".join(f"{k}={json.dumps(v, ensure_ascii=False)[:160]}" for k, v in rest.items())
            out.append(f"[{dt:7.2f}s] {kind:<14} {body}")
    return "\n".join(out)
