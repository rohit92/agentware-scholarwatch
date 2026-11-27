"""CLI.

  python -m scholarwatch run [--provider mock|ollama|gemini] [--fixtures DIR] [--monitor] [--send]
  python -m scholarwatch watch --every 3600 ...     run on a schedule until killed
  python -m scholarwatch replay <run_id | path.jsonl>
  python -m scholarwatch kill                       pull the kill switch for a running agent
"""
from __future__ import annotations

import argparse
import os
import signal
import sys
import time
from pathlib import Path

from .agent import Agent
from .trace import replay


def load_env(path: Path = Path(".env")):
    if not path.exists():
        return
    for line in path.read_text().splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            k, v = line.split("=", 1)
            os.environ.setdefault(k.strip(), v.strip())


def main(argv=None):
    load_env()
    ap = argparse.ArgumentParser(prog="scholarwatch")
    sub = ap.add_subparsers(dest="cmd", required=True)
    for name in ("run", "watch"):
        p = sub.add_parser(name)
        p.add_argument("--config", default="watch.toml")
        p.add_argument("--workspace", default="workspace")
        p.add_argument("--provider", default=os.environ.get("SCHOLARWATCH_PROVIDER", "mock"),
                       choices=["mock", "ollama", "gemini"])
        p.add_argument("--fixtures", help="offline demo data dir (no network)")
        p.add_argument("--monitor", action="store_true", help="serve the live monitor on 127.0.0.1:8765")
        p.add_argument("--port", type=int, default=8765)
        p.add_argument("--send", action="store_true", help="allow emailing the brief to allow-listed addresses")
        if name == "watch":
            p.add_argument("--every", type=int, default=3600, help="seconds between runs")
    r = sub.add_parser("replay")
    r.add_argument("run")
    r.add_argument("--workspace", default="workspace")
    k = sub.add_parser("kill")
    k.add_argument("--workspace", default="workspace")
    a = ap.parse_args(argv)

    if a.cmd == "replay":
        path = Path(a.run) if a.run.endswith(".jsonl") else Path(a.workspace) / "traces" / f"{a.run}.jsonl"
        print(replay(path))
        return 0
    if a.cmd == "kill":
        f = Path(a.workspace) / "KILL"
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(time.strftime("%Y-%m-%d %H:%M:%S"))
        print(f"kill switch set: {f}")
        return 0

    stale = Path(a.workspace) / "KILL"
    if stale.exists():
        print(f"{stale} exists from an earlier kill; remove it to run again.", file=sys.stderr)
        return 2

    while True:
        agent = Agent(a.config, a.workspace, a.provider, Path(a.fixtures) if a.fixtures else None, a.send)
        signal.signal(signal.SIGINT, lambda *_: agent.kill("Ctrl-C"))
        mon = None
        if a.monitor:
            mon = Monitor(agent, port=a.port).start()
            print(f"monitor: {mon.url}  (kill switch button there, or `python -m scholarwatch kill`)")
        print(f"run {agent.tracer.run_id} started (provider={agent.llm.name})")
        st = agent.run()
        print(f"run {st['run_id']}: {st['state']} · filed {len(st['filed'])} · quarantined {len(st['quarantined'])} · "
              f"blocked {len(st['blocked'])} · trace {agent.tracer.path}")
        if mon:
            mon.stop()
        if a.cmd == "run" or st["state"] == "killed":
            return 0 if st["state"] in ("done", "killed") else 1
        for _ in range(a.every):
            if agent.policy.killed():
                return 0
            time.sleep(1)


from .monitor import Monitor  # noqa: E402  (kept last so `replay` works without http deps)

if __name__ == "__main__":
    sys.exit(main())
