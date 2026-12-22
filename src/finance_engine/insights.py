"""The "point things out" layer: recurring-charge detection, anomaly/insight rules, and a
compact financial snapshot. Every finding carries the numbers behind it so the agent (or
the digest) can explain it."""

from __future__ import annotations

import sqlite3
import statistics
from dataclasses import asdict, dataclass, field
from datetime import date, timedelta

SEVERITY_ORDER = {"alert": 0, "warn": 1, "info": 2, "good": 3}


@dataclass
class Finding:
    severity: str            # alert | warn | info | good
    kind: str
    title: str
    detail: str
    data: dict = field(default_factory=dict)

    def as_dict(self) -> dict:
        return asdict(self)


def _rows(conn, sql, *args) -> list[dict]:
    return [dict(r) for r in conn.execute(sql, args).fetchall()]


def _one(conn, sql, *args) -> dict:
    r = conn.execute(sql, args).fetchone()
    return dict(r) if r else {}


def _money(x: float | None) -> str:
    if x is None:
        return "n/a"
    sign = "-" if x < 0 else ""
    return f"{sign}${abs(x):,.0f}" if abs(x) >= 100 else f"{sign}${abs(x):,.2f}"


# ---- recurring charges -----------------------------------------------------------------

CADENCES = [("weekly", 7, 2), ("biweekly", 14, 3), ("monthly", 30.4, 6), ("quarterly", 91, 12),
            ("annual", 365, 30)]
PER_YEAR = {"weekly": 52, "biweekly": 26, "monthly": 12, "quarterly": 4, "annual": 1}
NOT_SUBSCRIPTION_CATEGORIES = {"Groceries", "Dining", "Coffee", "Transportation", "Shopping",
                               "Rideshare & Delivery", "Bars & Alcohol", "Cash & ATM"}


def detect_recurring(conn: sqlite3.Connection, today: date | None = None) -> int:
    today = today or date.today()
    since = (today - timedelta(days=430)).isoformat()
    rows = _rows(conn, """
        SELECT COALESCE(merchant, description) AS m, category, posted_date AS d, -amount AS amt
        FROM transactions
        WHERE amount < 0 AND is_transfer = 0 AND is_pending = 0 AND posted_date >= ?
        ORDER BY posted_date""", since)
    by_m: dict[str, list[dict]] = {}
    for r in rows:
        by_m.setdefault(r["m"], []).append(r)

    found = []
    for m, txns in by_m.items():
        if len(txns) < 2:
            continue
        dates = [date.fromisoformat(t["d"]) for t in txns]
        gaps = [(b - a).days for a, b in zip(dates, dates[1:]) if (b - a).days > 0]
        if not gaps:
            continue
        med = statistics.median(gaps)
        cadence = next((name for name, days, tol in CADENCES if abs(med - days) <= tol), None)
        if not cadence:
            continue
        min_occ = 2 if cadence in ("annual", "quarterly") else 3
        if len(txns) < min_occ:
            continue
        regular = sum(1 for g in gaps if abs(g - med) <= max(3, med * 0.35)) / len(gaps)
        amts = [t["amt"] for t in txns]
        typical = statistics.median(amts)
        cv = statistics.pstdev(amts) / typical if typical else 1
        category = txns[-1]["category"]
        if regular < 0.6 or cv > 0.35:
            continue
        if category in NOT_SUBSCRIPTION_CATEGORIES and cv > 0.05:
            continue
        last = dates[-1]
        overdue = (today - last).days > med * 1.6 + 5
        prev_amt, changed_on = _price_change(amts, dates)
        found.append((m, category, cadence, round(typical, 2), round(amts[-1], 2), prev_amt, changed_on,
                      last.isoformat(), (last + timedelta(days=round(med))).isoformat(), len(txns),
                      round(amts[-1] * PER_YEAR[cadence], 2), dates[0].isoformat(),
                      "possibly_cancelled" if overdue else "active"))
    conn.execute("DELETE FROM recurring_charges")
    conn.executemany("INSERT INTO recurring_charges VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)", found)
    return len(found)


def _same(a: float, b: float) -> bool:
    return abs(a - b) <= max(0.01, 0.01 * max(a, b))


def _price_change(amts: list[float], dates: list[date]) -> tuple[float | None, str | None]:
    """Most recent step change between two stable runs (>=2 equal charges before, all equal after)."""
    for i in range(len(amts) - 1, 1, -1):
        if not _same(amts[i], amts[i - 1]):
            if _same(amts[i - 1], amts[i - 2]) and all(_same(a, amts[-1]) for a in amts[i:]):
                return round(amts[i - 1], 2), dates[i].isoformat()
            return None, None
    return None, None


# ---- snapshot --------------------------------------------------------------------------

def snapshot(conn: sqlite3.Connection) -> dict:
    nw = _rows(conn, "SELECT * FROM v_net_worth_daily WHERE is_complete = 1 ORDER BY date DESC LIMIT 400")
    latest = nw[0] if nw else {}
    def nw_ago(days):
        target = (date.today() - timedelta(days=days)).isoformat()
        return next((r["net_worth"] for r in nw if r["date"] <= target), None)
    cash = _rows(conn, "SELECT * FROM v_monthly_cashflow ORDER BY month DESC LIMIT 13")
    cur_month = date.today().strftime("%Y-%m")
    full = [r for r in cash if r["month"] < cur_month]
    return {
        "as_of": date.today().isoformat(),
        "net_worth": latest.get("net_worth"),
        "net_worth_change_30d": (latest.get("net_worth") - nw_ago(30)) if latest and nw_ago(30) is not None else None,
        "net_worth_change_365d": (latest.get("net_worth") - nw_ago(365)) if latest and nw_ago(365) is not None else None,
        "cash": latest.get("cash"), "investments": latest.get("investments"),
        "liabilities": latest.get("liabilities"),
        "this_month": next((r for r in cash if r["month"] == cur_month), None),
        "last_full_month": full[0] if full else None,
        "avg_savings_rate_6m": round(statistics.mean([r["savings_rate"] for r in full[:6] if r["savings_rate"] is not None]), 3)
            if any(r["savings_rate"] is not None for r in full[:6]) else None,
        "runway": _one(conn, "SELECT * FROM v_runway"),
        "budgets": _rows(conn, "SELECT * FROM v_budget_status"),
        "sync_health": _rows(conn, "SELECT * FROM v_sync_health"),
    }


# ---- findings --------------------------------------------------------------------------

def generate(conn: sqlite3.Connection, *, days: int = 30, large_txn_threshold: float = 300.0) -> list[Finding]:
    f: list[Finding] = []
    today = date.today()
    since = (today - timedelta(days=days)).isoformat()

    # Sync health
    for c in _rows(conn, "SELECT * FROM v_sync_health WHERE status NOT IN ('active', 'disabled')"):
        f.append(Finding("alert", "sync_health", f"{c['institution_name']} needs attention ({c['status']})",
                         "Run `uv run fin link` and click Reconnect. Data from this bank is not updating."
                         if c["status"] == "reauth_required" else (c["last_error"] or ""), c))

    # Large transactions
    for t in _rows(conn, """SELECT date, merchant, description, category, account_name, spend FROM v_transactions
                            WHERE date >= ? AND spend >= ? ORDER BY spend DESC LIMIT 10""",
                   since, large_txn_threshold):
        f.append(Finding("info", "large_transaction", f"{_money(t['spend'])} at {t['merchant'] or t['description']}",
                         f"{t['date']} · {t['category']} · {t['account_name']}", t))

    # Category spikes (projected this month vs 3-month average)
    if today.day >= 7:
        for c in _rows(conn, """SELECT * FROM v_category_trend
                                WHERE avg_3m > 50 AND projected_this_month > avg_3m * 1.3
                                  AND projected_this_month - avg_3m > 100
                                  AND category_group IN ('Essential','Lifestyle')"""):
            f.append(Finding("warn", "category_spike", f"{c['category']} is running hot",
                             f"On pace for {_money(c['projected_this_month'])} this month vs a "
                             f"{_money(c['avg_3m'])} 3-month average (spent {_money(c['this_month'])} so far).", c))

    # Budgets
    for b in _rows(conn, "SELECT * FROM v_budget_status WHERE status != 'ok'"):
        sev = "alert" if b["status"] == "over" else "warn"
        f.append(Finding(sev, "budget", f"{b['category']} budget: {b['status'].replace('_', ' ')}",
                         f"{_money(b['spent'])} of {_money(b['monthly_limit'])} spent, "
                         f"{b['pct_of_month_elapsed']:.0%} through the month; projected {_money(b['projected_month_end'])}.", b))

    # Recurring: new and price increases
    cutoff = (today - timedelta(days=45)).isoformat()
    for r in _rows(conn, "SELECT * FROM v_recurring WHERE first_seen >= ? AND status='active'",
                   (today - timedelta(days=100)).isoformat()):
        f.append(Finding("warn", "new_recurring", f"New recurring charge: {r['merchant']}",
                         f"{_money(r['typical_amount'])} {r['cadence']} (~{_money(r['annualized_cost'])}/yr), since {r['first_seen']}.", r))
    for r in _rows(conn, """SELECT * FROM v_recurring WHERE price_changed_on >= ? AND status = 'active'
                            AND last_amount > previous_amount""", (today - timedelta(days=180)).isoformat()):
        f.append(Finding("warn", "price_increase", f"Price increase: {r['merchant']}",
                         f"{_money(r['previous_amount'])} → {_money(r['last_amount'])} {r['cadence']} since "
                         f"{r['price_changed_on']} (+{_money((r['last_amount'] - r['previous_amount']) * r['annualized_cost'] / r['last_amount'])}/yr).", r))
    subs = _one(conn, """SELECT COUNT(*) AS n, ROUND(SUM(annualized_cost), 2) AS yearly FROM recurring_charges
                         WHERE status='active' AND category = 'Subscriptions'""")
    if subs.get("n"):
        f.append(Finding("info", "subscriptions_total", f"{subs['n']} active subscriptions ≈ {_money(subs['yearly'])}/yr",
                         "Ask: 'audit my subscriptions' to review which ones you still use.", subs))
    for r in _rows(conn, "SELECT * FROM v_recurring WHERE status='possibly_cancelled' AND last_date >= ?", cutoff):
        f.append(Finding("good", "recurring_stopped", f"{r['merchant']} looks cancelled",
                         f"Last {_money(r['last_amount'])} charge on {r['last_date']}; expected {r['next_expected']}.", r))

    # Fees & interest
    fees = _one(conn, "SELECT ROUND(SUM(cost), 2) AS total, COUNT(*) AS n FROM v_fees_interest WHERE date >= ?",
                (today - timedelta(days=90)).isoformat())
    if fees.get("n") and (fees.get("total") or 0) >= 5:
        f.append(Finding("warn", "fees", f"{_money(fees['total'])} in fees/interest in 90 days",
                         "Money leak: card interest, late, foreign-transaction or account fees. See v_fees_interest.", fees))

    # Credit utilization
    for c in _rows(conn, "SELECT * FROM v_balances_latest WHERE type='credit' AND utilization > 0.3"):
        f.append(Finding("info", "utilization", f"{c['name']} at {c['utilization']:.0%} utilization",
                         "Above 30% can dent your credit score if it reports at statement close.", c))

    # Savings rate & lifestyle creep
    cash = _rows(conn, "SELECT * FROM v_monthly_cashflow WHERE month < ? ORDER BY month DESC LIMIT 7",
                 today.strftime("%Y-%m"))
    if len(cash) >= 4 and cash[0]["savings_rate"] is not None:
        prior = [r["savings_rate"] for r in cash[1:] if r["savings_rate"] is not None]
        if prior:
            avg = statistics.mean(prior)
            sr = cash[0]["savings_rate"]
            sev = "good" if sr >= avg else "warn" if sr < avg - 0.1 else "info"
            f.append(Finding(sev, "savings_rate", f"Saved {sr:.0%} of income in {cash[0]['month']}",
                             f"Your prior {len(prior)}-month average is {avg:.0%}.", {"month": cash[0], "avg": avg}))
    creep = _one(conn, """
        SELECT SUM(CASE WHEN month >= strftime('%Y-%m','now','localtime','start of month','-3 month')
                         AND month < strftime('%Y-%m','now','localtime') THEN spend END) / 3 AS recent,
               SUM(CASE WHEN month >= strftime('%Y-%m','now','localtime','start of month','-15 month')
                         AND month < strftime('%Y-%m','now','localtime','start of month','-12 month') THEN spend END) / 3 AS year_ago
        FROM v_transactions WHERE category_group = 'Lifestyle' AND scope = 'personal'""")
    if creep.get("recent") and creep.get("year_ago") and creep["recent"] > creep["year_ago"] * 1.15:
        f.append(Finding("warn", "lifestyle_creep", "Lifestyle spending is up vs a year ago",
                         f"{_money(creep['recent'])}/mo over the last 3 months vs {_money(creep['year_ago'])}/mo "
                         "in the same period last year.", creep))

    # Small habitual spend
    habit = _rows(conn, """SELECT category, ROUND(SUM(spend), 2) AS spend, COUNT(*) AS n FROM v_transactions
                           WHERE date >= ? AND scope = 'personal' AND category IN ('Coffee','Rideshare & Delivery','Bars & Alcohol')
                           GROUP BY category HAVING n >= 6 ORDER BY spend DESC""", since)
    for h in habit:
        f.append(Finding("info", "habit", f"{h['category']}: {h['n']} purchases, {_money(h['spend'])} in {days} days",
                         f"≈ {_money(h['spend'] * 365 / days)}/yr at this pace.", h))

    # Idle cash
    rw = _one(conn, "SELECT * FROM v_runway")
    if rw.get("essential_runway_months") is not None:
        if rw["runway_months"] and rw["runway_months"] > 12:
            excess = rw["liquid_cash"] - 6 * (rw["avg_monthly_spend"] or 0)
            f.append(Finding("info", "idle_cash", f"{rw['runway_months']} months of spending sitting in cash",
                             f"Roughly {_money(excess)} beyond a 6-month cushion could be in high-yield savings or invested.", rw))

    # Investments
    tot = _one(conn, "SELECT SUM(value) AS v FROM v_holdings_latest").get("v") or 0
    if tot > 0:
        for h in _rows(conn, """SELECT ticker, security_name, security_type, SUM(value) AS value,
                                       SUM(value) / ? AS weight FROM v_holdings_latest
                                WHERE security_type IN ('equity', 'cryptocurrency') AND is_cash_equivalent = 0
                                GROUP BY ticker, security_name HAVING weight > 0.10""", tot):
            f.append(Finding("warn", "concentration", f"{h['ticker'] or h['security_name']} is {h['weight']:.0%} of your portfolio",
                             "Single-stock concentration risk; consider whether that's intentional.", h))
        cashpct = _one(conn, "SELECT pct FROM v_allocation WHERE asset_type='cash'").get("pct") or 0
        if cashpct > 0.10:
            f.append(Finding("info", "cash_drag", f"{cashpct:.0%} of your investment accounts is uninvested cash",
                             f"≈ {_money(cashpct * tot)} not invested. Intentional, or leftover from deposits/dividends?", {"pct": cashpct}))
        for h in _rows(conn, """SELECT institution, account_name, ticker, security_name, value, cost_basis,
                                       unrealized_gain, unrealized_pct FROM v_holdings_latest
                                WHERE is_taxable = 1 AND unrealized_gain < -1000 ORDER BY unrealized_gain LIMIT 5"""):
            f.append(Finding("info", "tax_loss_harvest", f"Tax-loss harvesting candidate: {h['ticker'] or h['security_name']}",
                             f"{_money(h['unrealized_gain'])} unrealized loss ({h['unrealized_pct']:.0%}) in a taxable account. "
                             "Mind wash-sale rules (30 days) if you swap into a similar fund.", h))

    # Data quality
    q = _one(conn, """SELECT SUM(CASE WHEN category='Uncategorized' THEN spend END) AS unc,
                             SUM(spend) AS total FROM v_transactions WHERE date >= ?""", since)
    if q.get("total") and q.get("unc") and q["unc"] / q["total"] > 0.08:
        f.append(Finding("info", "uncategorized", f"{q['unc'] / q['total']:.0%} of recent spend is uncategorized",
                         "Ask Claude to 'clean up my uncategorized transactions' to add rules.", q))

    f.sort(key=lambda x: SEVERITY_ORDER.get(x.severity, 9))
    return f
