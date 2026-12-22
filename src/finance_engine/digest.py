"""Weekly digest (Markdown) and push delivery (ntfy / Discord)."""

from __future__ import annotations

import sqlite3
from datetime import date, timedelta

import httpx

from .config import Settings
from .insights import _money, generate, snapshot

ICON = {"alert": "🔴", "warn": "🟠", "info": "🔵", "good": "🟢"}


def build(conn: sqlite3.Connection) -> str:
    s = snapshot(conn)
    today = date.today()
    week_ago = (today - timedelta(days=7)).isoformat()
    wk = conn.execute("SELECT ROUND(SUM(spend),2) FROM v_transactions WHERE scope = 'personal' AND date > ?", (week_ago,)).fetchone()[0] or 0
    base = conn.execute("SELECT ROUND(SUM(spend)/(90/7.0),2) FROM v_transactions WHERE scope = 'personal' AND date > ? AND date <= ?",
                        ((today - timedelta(days=97)).isoformat(), week_ago)).fetchone()[0] or 0
    top = conn.execute("""SELECT category, ROUND(SUM(spend),2) s FROM v_transactions WHERE scope = 'personal' AND date > ?
                          GROUP BY category HAVING s > 0 ORDER BY s DESC LIMIT 5""", (week_ago,)).fetchall()

    lines = [f"# Finance digest — week ending {today:%b %d, %Y}", ""]
    weeks = [r for r in conn.execute("""SELECT * FROM weekly_scores WHERE net_worth IS NOT NULL
                                         AND week_start < date(?, 'weekday 1', '-7 days')
                                         ORDER BY week_start DESC LIMIT 2""", (today.isoformat(),))] \
        if conn.execute("SELECT 1 FROM sqlite_master WHERE name='weekly_scores'").fetchone() else []
    if weeks:                                       # last full week vs the one before
        w = weeks[0]
        chg = f" ({'+' if w['net_worth'] >= weeks[1]['net_worth'] else ''}{_money(w['net_worth'] - weeks[1]['net_worth'])} vs prior week)" \
            if len(weeks) > 1 else ""
        lines.append(f"**Net worth:** {_money(w['net_worth'])}{chg}")
        if w["reachable"] is not None:
            lines.append(f"  Reachable now {_money(w['reachable'])} · retirement {_money(w['retirement'])} · "
                         f"home equity {_money(w['home_equity'])}")
        if w["invested"]:
            lines.append(f"**Moved into investments:** {_money(w['invested'])}")
    elif s["net_worth"] is not None:
        chg = s["net_worth_change_30d"]
        lines.append(f"**Net worth:** {_money(s['net_worth'])}" + (f" ({'+' if chg >= 0 else ''}{_money(chg)} 30d)" if chg is not None else ""))
    delta = (wk - base) / base if base else 0
    lines.append(f"**Spent this week:** {_money(wk)} vs {_money(base)} typical week ({delta:+.0%})")
    if s["this_month"]:
        m = s["this_month"]
        lines.append(f"**Month to date:** spent {_money(m['spend'])}, earned {_money(m['income'])}")
    budgets = conn.execute("SELECT * FROM v_budget_status").fetchall()
    if budgets:
        lim = sum(b["monthly_limit"] for b in budgets)
        spent = sum(max(0, b["spent"]) for b in budgets)
        nxt = date(today.year + today.month // 12, today.month % 12 + 1, 1)
        days_left = (nxt - today).days
        lines.append(f"**Budget:** {_money(spent)} of {_money(lim)} used, {_money(max(0, lim - spent))} left "
                     f"({_money(max(0, lim - spent) / days_left)}/day for {days_left} days)")
        flagged = [b for b in budgets if b["status"] != "ok"]
        if flagged:
            lines.append("  " + "; ".join(f"{b['category']} {_money(b['spent'])}/{_money(b['monthly_limit'])} "
                                          f"({'over' if b['status'] == 'over' else 'ahead of pace'})" for b in flagged))
    if s["avg_savings_rate_6m"] is not None:
        lines.append(f"**Savings rate (6-mo avg):** {s['avg_savings_rate_6m']:.0%}")
    if top:
        lines += ["", "**Top categories this week:** " + ", ".join(f"{r['category']} {_money(r['s'])}" for r in top)]
    findings = generate(conn, days=7)
    if findings:
        lines += ["", "## Worth a look"]
        lines += [f"- {ICON.get(f.severity, '•')} **{f.title}** — {f.detail}" for f in findings[:12]]
    lines += ["", "_Ask Claude anything about this: e.g. “why was this week high?”_"]
    return "\n".join(lines)


def send(settings: Settings, title: str, markdown: str) -> list[str]:
    sent = []
    if settings.ntfy_topic:
        httpx.post(f"https://ntfy.sh/{settings.ntfy_topic}", content=markdown.encode(),
                   headers={"Title": title, "Markdown": "yes"}, timeout=30).raise_for_status()
        sent.append("ntfy")
    if settings.discord_webhook:
        for i in range(0, len(markdown), 1900):
            httpx.post(settings.discord_webhook, json={"content": markdown[i:i + 1900]}, timeout=30).raise_for_status()
        sent.append("discord")
    return sent
