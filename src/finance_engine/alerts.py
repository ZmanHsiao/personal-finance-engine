"""Push alerts after each sync (ntfy / Discord, whichever is configured in .env).

Each alert fires once: its key is remembered in the meta table.
  - a budget category goes over, or runs well ahead of pace (after the first week)
  - a bank connection needs to be reconnected
  - mid-month reminder if this month's savings target hasn't been moved yet
"""

from __future__ import annotations

import sqlite3
from datetime import date

from .config import Settings
from .digest import send


def pending(conn: sqlite3.Connection) -> list[tuple[str, str, str]]:
    """[(key, title, message)] for alerts not sent yet."""
    from .planning import savings_tracker   # local: planning imports property/httpx
    today = date.today()
    month = today.strftime("%Y-%m")
    out = []
    for b in conn.execute("SELECT * FROM v_budget_status WHERE status != 'ok'").fetchall():
        if b["status"] == "on_pace_to_exceed" and today.day < 8:
            continue
        what = "over budget" if b["status"] == "over" else "ahead of pace"
        out.append((f"budget:{month}:{b['category']}:{b['status']}", f"{b['category']} {what}",
                    f"${b['spent']:,.0f} of ${b['monthly_limit']:,.0f} spent, "
                    f"{b['pct_of_month_elapsed']:.0%} through the month."))
    for c in conn.execute("SELECT * FROM v_sync_health WHERE status IN ('reauth_required', 'error')").fetchall():
        out.append((f"sync:{c['connection_id']}:{today}", f"{c['institution_name']} needs attention",
                    "Run `uv run fin link` and click Reconnect." if c["status"] == "reauth_required"
                    else (c["last_error"] or "Sync error.")))
    if today.day >= 15:
        s = savings_tracker(conn)
        if s["this_month"] < s["target"]:
            out.append((f"savings:{month}", "Savings plan reminder",
                        f"${s['this_month']:,.0f} of your ${s['target']:,.0f} target moved to savings this month."))
    sent = {k for (k,) in conn.execute("SELECT key FROM meta WHERE key LIKE 'alert:%'")}
    return [a for a in out if f"alert:{a[0]}" not in sent]


def run(conn: sqlite3.Connection, settings: Settings) -> int:
    if not (settings.ntfy_topic or settings.discord_webhook):
        return 0
    n = 0
    for key, title, msg in pending(conn):
        if send(settings, title, msg):
            conn.execute("INSERT OR REPLACE INTO meta(key, value) VALUES (?, ?)", (f"alert:{key}", date.today().isoformat()))
            n += 1
    conn.commit()
    return n
