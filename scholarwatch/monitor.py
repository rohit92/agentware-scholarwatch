"""Live monitor on http://127.0.0.1:8765 (localhost only).

GET /        page with current step, tool, cost and a live event feed
GET /status  JSON snapshot
GET /events  Server-Sent Events, one per trace event
POST /kill   kill switch: stops the run and cancels pending tool calls
"""
from __future__ import annotations

import json
import queue
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

PAGE = """<!doctype html><meta charset=utf-8><title>ScholarWatch monitor</title>
<style>body{font:14px system-ui;margin:24px;background:#0f1115;color:#e6e6e6}
.k{color:#9aa}#ev{font:12px ui-monospace,monospace;white-space:pre-wrap;max-height:60vh;overflow:auto;
background:#161a22;padding:12px;border-radius:8px}button{background:#c0392b;color:#fff;border:0;
padding:10px 18px;border-radius:8px;font-weight:600;cursor:pointer}.row{display:flex;gap:24px;margin:12px 0}</style>
<h2>ScholarWatch <span id=state class=k></span></h2>
<div class=row><div>Step: <b id=step></b></div><div>Tool: <b id=tool></b></div>
<div>LLM calls: <b id=calls></b></div><div>Cost: $<b id=cost></b></div>
<div>Filed: <b id=filed></b></div><div>Blocked: <b id=blocked></b></div></div>
<button onclick="fetch('/kill',{method:'POST'})">KILL SWITCH</button>
<h3>Events</h3><div id=ev></div>
<script>
const $=id=>document.getElementById(id);
async function poll(){const s=await (await fetch('/status')).json();$('state').textContent=s.state;
$('step').textContent=s.step;$('tool').textContent=s.tool||'-';$('calls').textContent=s.llm_calls;
$('cost').textContent=(+s.cost_usd).toFixed(4);$('filed').textContent=s.filed.length;$('blocked').textContent=s.blocked.length}
setInterval(poll,1000);poll();
new EventSource('/events').onmessage=e=>{const d=JSON.parse(e.data);const el=$('ev');
el.textContent+=`${new Date(d.t*1000).toLocaleTimeString()} [${d.step}] ${d.kind} ${JSON.stringify(Object.fromEntries(Object.entries(d).filter(([k])=>!['t','run','step','kind'].includes(k)))).slice(0,220)}\\n`;
el.scrollTop=el.scrollHeight};
</script>"""


class Monitor:
    def __init__(self, agent, host: str = "127.0.0.1", port: int = 8765):
        self.agent = agent
        self.subs: list[queue.Queue] = []
        agent.tracer.subscribe(self._broadcast)
        mon = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, format, *args):
                pass

            def _send(self, code, body, ctype):
                data = body.encode() if isinstance(body, str) else body
                self.send_response(code)
                self.send_header("content-type", ctype)
                self.send_header("content-length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_GET(self):
                if self.path == "/":
                    self._send(200, PAGE, "text/html; charset=utf-8")
                elif self.path == "/status":
                    self._send(200, json.dumps(mon.agent.status, default=str), "application/json")
                elif self.path == "/events":
                    q: queue.Queue = queue.Queue(maxsize=1000)
                    mon.subs.append(q)
                    self.send_response(200)
                    self.send_header("content-type", "text/event-stream")
                    self.send_header("cache-control", "no-cache")
                    self.end_headers()
                    try:
                        while True:
                            try:
                                ev = q.get(timeout=15)
                                self.wfile.write(f"data: {json.dumps(ev, default=str)}\n\n".encode())
                            except queue.Empty:
                                self.wfile.write(b": ping\n\n")
                            self.wfile.flush()
                    except (BrokenPipeError, ConnectionResetError):
                        pass
                    finally:
                        mon.subs.remove(q)
                else:
                    self._send(404, "not found", "text/plain")

            def do_POST(self):
                if self.path == "/kill":
                    mon.agent.kill("POST /kill from monitor")
                    self._send(200, '{"killed": true}', "application/json")
                else:
                    self._send(404, "not found", "text/plain")

        self.server = ThreadingHTTPServer((host, port), H)
        self.server.daemon_threads = True
        self.url = f"http://{host}:{self.server.server_port}"

    def _broadcast(self, ev: dict):
        for q in list(self.subs):
            try:
                q.put_nowait(ev)
            except queue.Full:
                pass

    def start(self):
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        return self

    def stop(self):
        self.server.shutdown()
