"""Serve the dashboard pages locally with a Sync button, so a refresh doesn't need a terminal.

Binds to 127.0.0.1 only (WSL 2 forwards localhost, so the Windows browser can open it). Requests must
name localhost in the Host header (blocks DNS-rebinding sites from reading the pages), and a sync needs
the per-run token that is only written into pages served from here.
Run on demand: uv run fin serve --open  ->  http://localhost:8090 (stops by itself when idle)
"""

from __future__ import annotations

import json
import secrets
import shutil
import subprocess
import threading
import time
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from . import db
from .config import Settings

PAGES = ("dashboard.html", "month.html", "rental.html")

BAR = """<div id="syncbar" style="position:fixed;right:18px;bottom:18px;z-index:50;display:flex;gap:10px;align-items:center;
 background:var(--surface-1,#1e1e1e);border:1px solid var(--border,#444);border-radius:10px;padding:8px 10px;font:13px system-ui,sans-serif;
 box-shadow:0 4px 18px rgba(0,0,0,.35)"><span id="syncmsg" style="color:var(--text-secondary,#aaa)"></span>
<button id="syncbtn" style="font:inherit;font-weight:600;padding:6px 14px;border-radius:8px;border:0;cursor:pointer;
 background:var(--s1,#3b82f6);color:#fff">Sync now</button></div>
<script>(function () {
  const b = document.getElementById('syncbtn'), m = document.getElementById('syncmsg');
  m.textContent = 'Last synced __LAST__';
  b.onclick = async () => {
    b.disabled = true; b.textContent = 'Syncing…'; m.textContent = 'Pulling from the banks, about a minute';
    try {
      const r = await fetch('/api/sync', {method: 'POST', headers: {'X-Token': '__TOKEN__'}}), j = await r.json();
      if (!r.ok) throw new Error(j.error || r.status);
      const bad = j.connections.filter(c => c.status !== 'active');
      m.textContent = bad.length ? 'Needs attention: ' + bad.map(c => c.institution + ' (' + c.status + ')').join(', ') : 'Done, reloading';
      setTimeout(() => location.reload(), bad.length ? 4000 : 600);
    } catch (e) { m.textContent = 'Sync failed: ' + e.message; b.disabled = false; b.textContent = 'Sync now'; }
  };
})();</script>"""


def make_handler(settings: Settings, port: int):
    token, lock = secrets.token_urlsafe(24), threading.Lock()
    hosts = {f"localhost:{port}", f"127.0.0.1:{port}"}

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):
            pass

        def _send(self, code: int, body: bytes, ctype: str):
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def _json(self, code: int, obj):
            self._send(code, json.dumps(obj).encode(), "application/json")

        def do_GET(self):
            if self.headers.get("Host") not in hosts:
                return self._json(403, {"error": "open it at http://localhost:%d" % port})
            name = self.path.split("?")[0].lstrip("/") or "month.html"
            if name not in PAGES or not (settings.reports_dir / name).exists():
                return self._json(404, {"error": "not found"})
            c = db.connect(settings.db_path)
            try:
                last = c.execute("SELECT MAX(last_synced_at) FROM connections").fetchone()[0]
            finally:
                c.close()
            last = (datetime.fromisoformat(last).replace(tzinfo=timezone.utc).astimezone().strftime("%b %-d, %-I:%M %p")
                    if last else "never")                 # stored in UTC
            page = (settings.reports_dir / name).read_text()
            bar = BAR.replace("__TOKEN__", token).replace("__LAST__", last)
            self._send(200, page.replace("</body>", bar + "</body>", 1).encode(), "text/html; charset=utf-8")

        def do_POST(self):
            if self.headers.get("Host") not in hosts or self.headers.get("X-Token") != token:
                return self._json(403, {"error": "reload the page and try again"})
            if self.path != "/api/sync":
                return self._json(404, {"error": "not found"})
            if not lock.acquire(blocking=False):
                return self._json(409, {"error": "a sync is already running"})
            try:
                from .sync import sync_all            # also rebuilds the pages
                c = db.connect(settings.db_path)
                try:
                    reps = sync_all(c, settings)
                finally:
                    c.close()
                self._json(200, {"connections": [{"institution": r.institution, "status": r.status} for r in reps]})
            except Exception as e:  # noqa: BLE001 — report it in the page; never echo secrets
                self._json(500, {"error": type(e).__name__})
            finally:
                lock.release()

    return Handler


def serve(settings: Settings, port: int = 8090, open_browser: bool = False, idle_minutes: float = 30) -> None:
    """Runs until Ctrl+C, or stops by itself after idle_minutes with no page loads or syncs."""
    handler = make_handler(settings, port)
    seen = [time.monotonic()]
    handle = handler.handle

    def touch(self):
        seen[0] = time.monotonic()
        handle(self)
    handler.handle = touch
    srv = ThreadingHTTPServer(("127.0.0.1", port), handler)

    def watch():
        while time.monotonic() - seen[0] < idle_minutes * 60:
            time.sleep(15)
        print(f"No activity for {idle_minutes:.0f} minutes; stopping.")
        srv.shutdown()
    threading.Thread(target=watch, daemon=True).start()
    url = f"http://localhost:{port}/"
    print(f"Open {url} (This month), {url}dashboard.html or {url}rental.html. "
          f"Stops after {idle_minutes:.0f} idle minutes, or Ctrl+C.")
    if open_browser:
        subprocess.run(["explorer.exe", url] if shutil.which("explorer.exe") else ["xdg-open", url], check=False)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        srv.server_close()
