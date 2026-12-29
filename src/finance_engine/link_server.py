"""Local page for linking banks (Teller Connect / Plaid Link) and reconnecting them.

Binds to 127.0.0.1 only; WSL 2 forwards localhost so the Windows browser can open it.
Run: uv run fin link   ->  http://localhost:8080
"""

from __future__ import annotations

import html
import json
import secrets
import sqlite3
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from . import db
from .config import Settings
from .providers.plaid import PlaidClient
from .sync import access_token, add_connection, mark_reconnected

PAGE = """<!doctype html><html><head><meta charset="utf-8"><title>Finance Engine · Connect</title>
<meta name="viewport" content="width=device-width,initial-scale=1">
<style>
 body{font:15px/1.5 system-ui,sans-serif;max-width:760px;margin:40px auto;padding:0 16px;color:#1a1a1a}
 h1{font-size:22px} h2{font-size:16px;margin-top:32px}
 button{font:inherit;padding:8px 14px;border-radius:8px;border:1px solid #888;background:#fff;cursor:pointer;margin:4px 6px 4px 0}
 button.primary{background:#1a1a1a;color:#fff;border-color:#1a1a1a}
 table{border-collapse:collapse;width:100%} td,th{padding:6px 8px;border-bottom:1px solid #ddd;text-align:left}
 .s-active{color:#137333}.s-reauth_required,.s-error{color:#b3261e;font-weight:600}
 .note{color:#555;font-size:13px} #msg{margin-top:12px;font-weight:600}
</style></head><body>
<h1>Connect your accounts</h1>
<p class="note">Plaid env: <b>__PLAID_ENV__</b>. Plaid Trial allows 10 institutions <i>ever</i>:
reconnect (don't re-add) a bank that needs login, and add each institution only once.</p>
<div>
 <button class="primary" onclick="plaid('bank')" __PLAID_DISABLED__>Add bank / credit card</button>
 <button class="primary" onclick="plaid('investments')" __PLAID_DISABLED__>Add brokerage / retirement</button>
 __TELLER_BUTTON__
</div>
<div id="msg"></div>
<h2>Connections</h2>
<table><tr><th>Institution</th><th>Via</th><th>Status</th><th>Last sync</th><th></th></tr>__ROWS__</table>
__TELLER_SCRIPT__
<script src="https://cdn.plaid.com/link/v2/stable/link-initialize.js"></script>
<script>
const CSRF = "__CSRF__";
const say = t => document.getElementById('msg').textContent = t;
async function post(url, body){
  const r = await fetch(url,{method:'POST',headers:{'Content-Type':'application/json','X-CSRF':CSRF},body:JSON.stringify(body||{})});
  const j = await r.json(); if(!r.ok) throw new Error(j.error||r.statusText); return j;
}
function teller(enrollmentId, connectionId){
  const tc = TellerConnect.setup({
    applicationId: "__TELLER_APP_ID__", environment: "__TELLER_ENV__",
    products: ["transactions","balance"], ...(enrollmentId ? {enrollmentId} : {}),
    onSuccess: async (e) => {
      try {
        await post('/api/teller/enrolled', {access_token: e.accessToken, enrollment_id: e.enrollment.id,
                    institution: e.enrollment.institution.name, connection_id: connectionId||null});
        say('Connected ' + e.enrollment.institution.name + '. Syncing…');
        await post('/api/sync'); location.reload();
      } catch(err){ say('Error: ' + err.message); }
    },
    onExit: () => say('')
  });
  tc.open();
}
async function plaid(kind, connectionId, addProducts){
  try {
    const {link_token} = await post('/api/plaid/link_token', {kind, connection_id: connectionId||null, add_products: addProducts||null});
    const h = Plaid.create({token: link_token,
      onSuccess: async (public_token, meta) => {
        try {
          if (connectionId) { await post('/api/plaid/reconnected', {connection_id: connectionId, add_products: addProducts||null}); }
          else { await post('/api/plaid/exchange', {public_token, kind, institution: meta.institution ? meta.institution.name : 'Unknown'}); }
          say('Connected. Syncing…'); await post('/api/sync'); location.reload();
        } catch(err){ say('Error: ' + err.message); }
      },
      onExit: (err) => { if (err) say('Plaid: ' + (err.display_message || err.error_message || err.error_code)); }
    });
    h.open();
  } catch(err){ say('Error: ' + err.message); }
}
async function syncNow(){ say('Syncing…'); try{ await post('/api/sync'); location.reload(); }catch(e){ say('Error: '+e.message);} }
</script>
<p><button onclick="syncNow()">Sync now</button></p>
</body></html>"""


def make_handler(settings: Settings):
    csrf = secrets.token_urlsafe(24)

    def conn() -> sqlite3.Connection:
        return db.connect(settings.db_path)

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):  # never log request bodies (tokens)
            pass

        def _json(self, code: int, obj):
            body = json.dumps(obj).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            if self.path not in ("/", "/index.html"):
                return self._json(404, {"error": "not found"})
            c = conn()
            rows = []
            for r in c.execute("SELECT * FROM connections WHERE provider != 'manual' ORDER BY id"):
                if r["provider"] == "teller":
                    btn = f"<button onclick=\"teller('{html.escape(r['provider_item_id'])}', {r['id']})\">Reconnect</button>"
                else:
                    kind = "investments" if "investments" in r["products"] else "bank"
                    btn = f"<button onclick=\"plaid('{kind}', {r['id']})\">Reconnect</button>"
                    has_inv = c.execute("SELECT 1 FROM accounts WHERE connection_id=? AND type='investment'",
                                        (r["id"],)).fetchone()
                    if has_inv and "investments" not in r["products"].split(","):
                        btn += (f" <button class='primary' onclick=\"plaid('{kind}', {r['id']}, ['investments'])\">"
                                "Grant investments access</button>")
                rows.append(f"<tr><td>{html.escape(r['institution_name'])}</td><td>{r['provider']}</td>"
                            f"<td class='s-{r['status']}'>{r['status']}</td><td>{r['last_synced_at'] or '—'}</td>"
                            f"<td>{btn}</td></tr>")
            c.close()
            page = (PAGE.replace("__ROWS__", "".join(rows) or "<tr><td colspan=5>None yet</td></tr>")
                    .replace("__TELLER_APP_ID__", html.escape(settings.teller_app_id))
                    .replace("__TELLER_ENV__", html.escape(settings.teller_env))
                    .replace("__PLAID_ENV__", html.escape(settings.plaid_env))
                    .replace("__TELLER_BUTTON__", "<button onclick=\"teller()\">Add via Teller</button>"
                             if settings.teller_configured else "")
                    .replace("__TELLER_SCRIPT__", '<script src="https://cdn.teller.io/connect/connect.js"></script>'
                             if settings.teller_configured else "")
                    .replace("__PLAID_DISABLED__", "" if settings.plaid_configured else "disabled title='Set PLAID_CLIENT_ID/SECRET in .env'")
                    .replace("__CSRF__", csrf))
            body = page.encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_POST(self):
            if self.headers.get("X-CSRF") != csrf:
                return self._json(403, {"error": "bad csrf token; reload the page"})
            n = int(self.headers.get("Content-Length") or 0)
            body = json.loads(self.rfile.read(n) or b"{}")
            c = conn()
            try:
                if self.path == "/api/teller/enrolled":
                    if body.get("connection_id"):
                        mark_reconnected(c, int(body["connection_id"]), body["access_token"], settings)
                    else:
                        add_connection(c, settings, provider="teller", institution=body["institution"],
                                       item_id=body["enrollment_id"], access_token=body["access_token"],
                                       products=["transactions", "balance"])
                    return self._json(200, {"ok": True})
                if self.path == "/api/plaid/link_token":
                    client = PlaidClient(settings.plaid_client_id, settings.plaid_secret, settings.plaid_env)
                    token = None
                    if body.get("connection_id"):
                        token = access_token(c, settings, int(body["connection_id"]))
                    products = ["investments"] if body.get("kind") == "investments" else ["transactions"]
                    lt = client.link_token(products=products, access_token=token,
                                           redirect_uri=settings.plaid_redirect_uri,
                                           add_products=body.get("add_products"))
                    return self._json(200, {"link_token": lt})
                if self.path == "/api/plaid/exchange":
                    client = PlaidClient(settings.plaid_client_id, settings.plaid_secret, settings.plaid_env)
                    tok, item_id = client.exchange(body["public_token"])
                    products = ["investments"] if body.get("kind") == "investments" else ["transactions"]
                    # Persist immediately (and back up) — a lost Plaid token burns a Trial slot.
                    add_connection(c, settings, provider="plaid", institution=body.get("institution", "Unknown"),
                                   item_id=item_id, access_token=tok, products=products)
                    db.backup(c, settings.backups_dir)
                    return self._json(200, {"ok": True})
                if self.path == "/api/plaid/reconnected":
                    cid = int(body["connection_id"])
                    mark_reconnected(c, cid, None, settings)
                    for p in body.get("add_products") or []:
                        cur = c.execute("SELECT products FROM connections WHERE id=?", (cid,)).fetchone()[0]
                        if p not in cur.split(","):
                            c.execute("UPDATE connections SET products=? WHERE id=?",
                                      (",".join(filter(None, [cur, p])), cid))
                    c.commit()
                    return self._json(200, {"ok": True})
                if self.path == "/api/sync":
                    from .sync import sync_all
                    reps = sync_all(c, settings)
                    return self._json(200, {"reports": [r.__dict__ for r in reps]})
                return self._json(404, {"error": "not found"})
            except Exception as e:  # noqa: BLE001
                return self._json(500, {"error": f"{type(e).__name__}: {e}"})
            finally:
                c.close()

    return Handler


def serve(settings: Settings, port: int = 8080) -> None:
    srv = ThreadingHTTPServer(("127.0.0.1", port), make_handler(settings))
    print(f"Open http://localhost:{port} in your browser (Ctrl+C to stop)")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
