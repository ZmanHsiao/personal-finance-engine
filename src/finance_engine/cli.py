"""`fin` command line. Run `uv run fin --help`."""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
from datetime import date
from pathlib import Path

from . import crypto, db
from .config import PROJECT_ROOT, load_settings


def _conn(s):
    return db.connect(s.db_path)


def cmd_init(s, a):
    created = crypto.create_key(s.key_file)
    env = PROJECT_ROOT / ".env"
    if not env.exists():
        shutil.copy(PROJECT_ROOT / ".env.example", env)
        env.chmod(0o600)
        print(f"Created {env} — fill in your Plaid keys.")
    _conn(s).close()
    print(f"Database ready at {s.db_path}")
    mcp = PROJECT_ROOT / ".mcp.json"                 # machine-specific paths, so generated here and gitignored
    if not mcp.exists():
        uv = shutil.which("uv") or str(Path.home() / ".local/bin/uv")
        mcp.write_text(json.dumps({"mcpServers": {"finance": {
            "command": uv, "args": ["--directory", str(PROJECT_ROOT), "run", "--frozen", "fin-mcp"]}}}, indent=2) + "\n")
        print(f"Created {mcp}: Claude Code opened in this folder now has the finance tools.")
    if created:
        print(f"\nNew encryption key: {s.key_file}\n"
              "  !! Back this key up NOW (e.g. password manager). Without it, stored bank tokens are\n"
              "     unrecoverable and Plaid Trial slots would be burned re-linking.\n"
              f"     Show it with:  cat {s.key_file}")
    else:
        print(f"Encryption key exists: {s.key_file}")


def cmd_link(s, a):
    from .link_server import serve
    serve(s, a.port)


def cmd_serve(s, a):
    from .reports_server import serve
    serve(s, a.port, open_browser=a.open, idle_minutes=a.idle)


def cmd_sync(s, a):
    from .sync import is_stale, sync_all
    conn = _conn(s)
    if not a.force and a.if_older_than and not is_stale(conn, a.if_older_than):
        print("Fresh enough; skipping.")
        return
    reps = sync_all(conn, s, only=a.connection)
    if not reps:
        print("No connections yet. Run `uv run fin link`.")
    for r in reps:
        line = f"{r.institution:<22} {r.provider:<7} {r.status:<16} +{r.added} ~{r.modified} -{r.removed}"
        print(line + (f"  ERROR: {r.error}" if r.error else ""))
        for w in r.warnings:
            print(f"    warning: {w}")
    if a.backup:
        print("Backup:", db.backup(conn, s.backups_dir))
    if any(r.status != "active" for r in reps) and (s.ntfy_topic or s.discord_webhook):
        from .digest import send
        bad = [f"- {r.institution}: {r.status} — {r.error}" for r in reps if r.status != "active"]
        send(s, "Finance sync needs attention", "Run `uv run fin link` and reconnect:\n" + "\n".join(bad))


def cmd_status(s, a):
    conn = _conn(s)
    for r in conn.execute("SELECT * FROM v_sync_health"):
        print(f"[{r['connection_id']}] {r['institution_name']:<22} {r['provider']:<7} {r['status']:<16} "
              f"last sync {r['last_synced_at'] or 'never'}" + (f"\n     {r['last_error']}" if r['last_error'] else ""))
    print()
    for r in conn.execute("SELECT institution, name, type, mask, signed_balance, snapshot_date FROM v_balances_latest"):
        print(f"  {r['institution']:<18} {r['name']:<28} {r['type']:<11} {r['signed_balance'] or 0:>12,.2f}  ({r['snapshot_date']})")
    t = conn.execute("SELECT COUNT(*), MIN(posted_date), MAX(posted_date) FROM transactions").fetchone()
    print(f"\n{t[0]} transactions, {t[1]} → {t[2]}")


def cmd_categorize(s, a):
    from .categorize import categorize_all, load_rules
    from .insights import detect_recurring
    conn = _conn(s)
    n = categorize_all(conn, load_rules(s.rules_file))
    detect_recurring(conn)
    conn.commit()
    unc = conn.execute("SELECT COUNT(*) FROM transactions WHERE category='Uncategorized'").fetchone()[0]
    print(f"Categorized {n} transactions ({unc} uncategorized).")


def cmd_rules_test(s, a):
    from .categorize import clean_merchant, load_rules
    rs = load_rules(s.rules_file)
    m = clean_merchant(None, a.description)
    text = f"{m} | {a.description}"
    for r in rs.rules:
        if r.matches(text, a.amount, a.account_type):
            print(f"merchant={r.merchant or m!r} category={r.category} transfer={r.transfer} (rule /{r.pattern.pattern}/)")
            return
    print(f"merchant={m!r} → no rule matched (would fall back to provider category / Uncategorized)")


def cmd_insights(s, a):
    from .insights import generate
    for f in generate(_conn(s), days=a.days):
        print(f"[{f.severity:>5}] {f.title}\n        {f.detail}")


def cmd_digest(s, a):
    from .digest import build, send
    md = build(_conn(s))
    s.reports_dir.mkdir(parents=True, exist_ok=True)
    out = s.reports_dir / f"digest-{date.today()}.md"
    out.write_text(md)
    print(md)
    print(f"\nSaved {out}")
    if a.send:
        print("Sent via:", ", ".join(send(s, "Weekly finance digest", md)) or "nothing configured (set NTFY_TOPIC or DISCORD_WEBHOOK_URL)")


def cmd_dashboard(s, a):
    from .dashboard import write
    out = write(_conn(s), s.reports_dir / "dashboard.html")
    for name in ("dashboard.html", "month.html", "rental.html"):
        print(out.with_name(name))
    if a.rental or a.month:
        out = out.with_name("rental.html" if a.rental else "month.html")
    if a.open:
        win = subprocess.run(["wslpath", "-w", str(out)], capture_output=True, text=True).stdout.strip()
        subprocess.run(["explorer.exe", win] if win else ["xdg-open", str(out)], check=False)


def cmd_budget(s, a):
    conn = _conn(s)
    if a.category:
        if a.remove:
            db.set_budget(conn, a.category, None)
        elif a.amount is None:
            sys.exit("Give an amount, e.g.  fin budget Dining 800   or  fin budget Travel 5000 --yearly   (or --remove)")
        else:
            try:
                db.set_budget(conn, a.category, a.amount, "year" if a.yearly else "month")
            except ValueError as e:
                sys.exit(str(e))
    rows = conn.execute("SELECT * FROM v_budget_status ORDER BY category").fetchall()
    yearly = conn.execute("SELECT * FROM v_budget_yearly ORDER BY category").fetchall()
    if not rows and not yearly:
        print("No budgets yet. Example:  uv run fin budget Dining 800")
    for r in rows:
        pace = f"pace -> ${r['projected_month_end']:,.0f}" if r["pct_of_month_elapsed"] >= 0.25 else ""
        print(f"{r['category']:<22} ${r['spent']:>8,.0f} of ${r['monthly_limit']:>6,.0f}  "
              f"({r['pct_used']:>4.0%})  {r['status'].replace('_', ' '):<18} {pace}")
    if yearly:
        print("This year:")
    for r in yearly:
        print(f"{r['category']:<22} ${r['spent']:>8,.0f} of ${r['yearly_limit']:>6,.0f}  ({r['pct_used']:>4.0%})  {r['status']}")


def cmd_set(s, a):
    from .planning import SETTINGS
    conn = _conn(s)
    known = lambda k: k in SETTINGS or k.startswith("card.")
    toks = ([a.key] if a.key else []) + list(a.value)
    if len(toks) >= 4 and len(toks) % 2 == 0 and all(known(k) for k in toks[::2]):
        pairs = list(zip(toks[::2], toks[1::2]))            # fin set k1 v1 k2 v2 ...
    else:
        pairs = [(a.key, " ".join(a.value) or None)] if a.key else []
    for key, value in pairs:
        if not known(key):
            sys.exit(f"Unknown setting {key}. Run `fin set` to list them.")
        db.set_setting(conn, key, value)
    if any(k.startswith(("home.", "mortgage.")) for k, _ in pairs):
        from . import property as home
        print(home.update(conn))
    current = db.all_settings(conn)
    for k, (default, desc) in SETTINGS.items():
        vals = {ck: cv for ck, cv in current.items() if ck.startswith("card.")} if k == "card.<last4>" else {k: current.get(k, default)}
        for ck, cv in vals.items():
            print(f"{ck:<24} {'' if cv is None else cv!s:<14} {desc}")


def cmd_context(s, a):
    from .context import write
    print(write(_conn(s), s.context_dir))


def cmd_audit(s, a):
    from .audit import run
    for f in run(_conn(s)) or [{"check": "OK", "what": "nothing missing found", "amount": 0, "count": 0, "why": "", "items": []}]:
        print(f"{f['check']:<30} {f['what']:<36} {f['amount']:>12,.2f}  {f['why']}")
        for i in f["items"][:8]:
            print(f"{'':<32}{i}")


def cmd_stays(s, a):
    from .stays import import_csv, metrics
    conn = _conn(s)
    if a.action == "import":
        if not a.file:
            raise SystemExit("usage: fin stays import bookings.csv")
        r = import_csv(conn, Path(a.file))
        print(f"Imported {r['stays']} stays ({r['from']} to {r['to']}); payouts kept ${r['payout']:,.2f}.")
        from .dashboard import write
        write(conn, s.reports_dir / "dashboard.html")
        return
    m = metrics(conn)
    if not m:
        print("No stays yet: export the books' Bookings tab to CSV and run fin stays import <file>.")
        return
    t = m["periods"]["ttm"]
    print(f"{m['count']} stays since {m['first']}. Last 12 full months: {t['nights']} nights, "
          f"{(t['occupancy'] or 0):.0%} occupied, ${t['adr'] or 0:,.0f} net per night, {t['stays']} stays.")
    for u in m["upcoming"]:
        print(f"  {u['check_in']} → {u['check_out']}  {u['listing']:<11} {u['platform']:<7} ${u['payout']:,.2f}")


def cmd_note(s, a):
    from .context import add_note, write
    if not a.text:
        p = s.context_dir / "notes.md"
        print(p.read_text() if p.exists() else "No notes yet.")
        return
    print("Added:", add_note(s.context_dir, " ".join(a.text)))
    write(_conn(s), s.context_dir)


def cmd_alerts(s, a):
    from .alerts import pending
    from .digest import send
    if a.test:
        print("Sent via:", ", ".join(send(s, "Finance alerts are on", "Test from your finance engine.")) or "nothing configured (NTFY_TOPIC)")
        return
    for key, title, msg in pending(_conn(s)):
        print(f"[{key}] {title}: {msg}")


def cmd_backup(s, a):
    print(db.backup(_conn(s), s.backups_dir))


def cmd_demo(s, a):
    if s.db_path.name == "ledger.db" and not a.yes:
        sys.exit("Refusing to write demo data into ledger.db. Use: FIN_DB=data/demo/demo.db uv run fin demo")
    from .demo import build
    conn = _conn(s)
    build(conn, s, rental=True)
    print(f"Demo data written to {s.db_path}")


def cmd_plaid_sandbox(s, a):
    """Create a Plaid Sandbox item without a browser (uses no Trial slots)."""
    from .providers.plaid import PlaidClient
    from .sync import add_connection
    if s.plaid_env != "sandbox":
        sys.exit("Only allowed with PLAID_ENV=sandbox")
    c = PlaidClient(s.plaid_client_id, s.plaid_secret, "sandbox")
    products = ["investments"] if a.investments else ["transactions"]
    pub = c.sandbox_public_token(a.institution, products)
    tok, item = c.exchange(pub)
    cid = add_connection(_conn(s), s, provider="plaid", institution=f"Sandbox {a.institution}",
                         item_id=item, access_token=tok, products=products)
    print(f"Sandbox connection {cid} created. Now: uv run fin sync")


def cmd_install_systemd(s, a):
    unit_dir = Path.home() / ".config/systemd/user"
    unit_dir.mkdir(parents=True, exist_ok=True)
    uv = shutil.which("uv") or str(Path.home() / ".local/bin/uv")
    for src in (PROJECT_ROOT / "deploy/systemd").glob("*"):
        text = src.read_text().replace("@PROJECT@", str(PROJECT_ROOT)).replace("@UV@", uv)
        (unit_dir / src.name).write_text(text)
        print("wrote", unit_dir / src.name)
    for cmd in (["systemctl", "--user", "daemon-reload"],
                ["systemctl", "--user", "enable", "--now", "fin-sync.timer", "fin-digest.timer"]):
        print("$", " ".join(cmd))
        subprocess.run(cmd, check=False)
    print("\nTip: `loginctl enable-linger $USER` keeps timers running without an open shell.")


def main(argv=None):
    p = argparse.ArgumentParser(prog="fin", description="Personal finance engine")
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("init", help="create .env, encryption key, database")
    sp = sub.add_parser("link", help="open the local page to connect / reconnect banks")
    sp.add_argument("--port", type=int, default=8080)
    sp = sub.add_parser("serve", help="serve the dashboard pages at http://localhost:8090 with a Sync button")
    sp.add_argument("--port", type=int, default=8090)
    sp.add_argument("--open", action="store_true", help="open it in your browser")
    sp.add_argument("--idle", type=float, default=30, metavar="MIN", help="stop after MIN minutes with no use")
    sp = sub.add_parser("sync", help="pull data from all connections")
    sp.add_argument("--force", action="store_true")
    sp.add_argument("--if-older-than", type=int, metavar="MIN", help="skip if synced within MIN minutes")
    sp.add_argument("--connection", type=int)
    sp.add_argument("--backup", action="store_true", help="back up the db afterwards")
    sub.add_parser("status", help="connections, balances, data range")
    sub.add_parser("categorize", help="re-apply rules.yaml to all transactions")
    sp = sub.add_parser("rules-test", help="see how a description would be categorized")
    sp.add_argument("description")
    sp.add_argument("--amount", type=float, default=-10.0)
    sp.add_argument("--account-type", default="depository")
    sp = sub.add_parser("insights", help="print findings")
    sp.add_argument("--days", type=int, default=30)
    sp = sub.add_parser("digest", help="build the weekly digest")
    sp.add_argument("--send", action="store_true")
    sp = sub.add_parser("dashboard", help="build data/reports/dashboard.html, month.html and rental.html")
    sp.add_argument("--open", action="store_true", help="open it in your browser")
    sp.add_argument("--rental", action="store_true", help="with --open, open the rental business review instead")
    sp.add_argument("--month", action="store_true", help="with --open, open this month's page instead")
    sp = sub.add_parser("budget", help="show budgets, or set one: fin budget Dining 800 (or Travel 5000 --yearly, Misc 250)")
    sp.add_argument("category", nargs="?")
    sp.add_argument("amount", nargs="?", type=float)
    sp.add_argument("--remove", action="store_true")
    sp.add_argument("--yearly", action="store_true", help="a budget for the whole calendar year (rare spending like travel)")
    sp = sub.add_parser("set", help="show settings, or set them: fin set savings.monthly_target 5000 [key value ...]")
    sp.add_argument("key", nargs="?")
    sp.add_argument("value", nargs="*")
    sub.add_parser("context", help="rebuild data/context/ (brief + CSVs for any AI); runs after every sync")
    sub.add_parser("audit", help="list money the ledger can't follow: unlinked cards, unknown transfers, gaps")
    sp = sub.add_parser("stays", help="rental stays: summary, or fin stays import bookings.csv (replaces all)")
    sp.add_argument("action", nargs="?", choices=["import"])
    sp.add_argument("file", nargs="?")
    sp = sub.add_parser("note", help='add a durable fact to the brief: fin note "partner pays half the rent"')
    sp.add_argument("text", nargs="*")
    sp = sub.add_parser("alerts", help="show alerts that would be sent; --test sends a test push")
    sp.add_argument("--test", action="store_true")
    sub.add_parser("backup", help="snapshot the db to data/backups")
    sp = sub.add_parser("demo", help="load synthetic data (use FIN_DB=data/demo.db)")
    sp.add_argument("--yes", action="store_true")
    sp = sub.add_parser("plaid-sandbox", help="create a Plaid sandbox item without a browser")
    sp.add_argument("--institution", default="ins_109508")
    sp.add_argument("--investments", action="store_true")
    sub.add_parser("install-systemd", help="install + enable daily sync and weekly digest timers")
    os.umask(0o077)
    a = p.parse_args(argv)
    s = load_settings()
    globals()[f"cmd_{a.cmd.replace('-', '_')}"](s, a)


if __name__ == "__main__":
    os.umask(0o077)
    main()
