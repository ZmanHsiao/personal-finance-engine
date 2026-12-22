"""Benchmarks: compare what you own with the S&P 500.

The S&P 500 index comes from FRED (Federal Reserve, free, daily; price only). Total return adds the
index's dividend yield (setting benchmark.sp500_yield) as a smooth daily accrual: an approximation,
stated wherever it's shown.

- holdings_vs_sp: each fund vs the S&P 500 over the same dates, using the prices your own trades and
  dividend reinvestments recorded (price return on both sides, so dividends don't skew it).
- property_vs_sp: every dated dollar put into or taken out of the home/rental, as if it had gone into
  the S&P 500 instead, compared with today's equity.
"""
from __future__ import annotations

import math
import re
import sqlite3
from datetime import date, datetime, timedelta

import httpx

from . import property as home
from .db import get_setting

FRED_URL = "https://fred.stlouisfed.org/graph/fredgraph.csv?id=SP500&cosd=2015-01-01"
SP500_FUNDS = re.compile(r"^(VOO|SPY|IVV|SPLG|FXAIX|SWPPX|VFIAX)$|500 ?(IDX|INDEX)|S&P 500", re.I)
CASH_LIKE = re.compile(r"^(CUR:|SWVXX|SPAXX|FDRXX|VMFXX|SNVXX|SNSXX)", re.I)


def refresh(conn: sqlite3.Connection, *, force: bool = False, transport=None) -> int:
    """Download the S&P 500 series from FRED, at most once a day. Returns rows stored."""
    key = "market.fetched:SP500"
    row = conn.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
    if row and not force and datetime.fromisoformat(row[0]) > datetime.now() - timedelta(hours=20):
        return 0
    with httpx.Client(timeout=60, transport=transport, follow_redirects=True) as client:
        resp = client.get(FRED_URL)
        resp.raise_for_status()
    rows = []
    for line in resp.text.splitlines()[1:]:
        d, _, v = line.partition(",")
        try:
            rows.append(("SP500", d, float(v)))
        except ValueError:                       # FRED marks holidays with "."
            continue
    conn.executemany("INSERT OR REPLACE INTO market_prices(series, date, value) VALUES (?,?,?)", rows)
    conn.execute("INSERT OR REPLACE INTO meta(key, value) VALUES (?, ?)", (key, datetime.now().isoformat()))
    conn.commit()
    return len(rows)


class Index:
    """S&P 500 lookups: price on or before a date, and total return with the dividend yield added."""

    def __init__(self, conn: sqlite3.Connection):
        self.rows = conn.execute("SELECT date, value FROM market_prices WHERE series='SP500' ORDER BY date").fetchall()
        self.dates = [r[0] for r in self.rows]
        y = get_setting(conn, "benchmark.sp500_yield")
        self.yld = (float(y) if y not in (None, "") else 1.3) / 100

    def __bool__(self):
        return bool(self.rows)

    @property
    def last_date(self) -> str:
        return self.dates[-1]

    def price(self, d: str) -> float | None:
        import bisect
        i = bisect.bisect_right(self.dates, d) - 1
        return self.rows[i][1] if i >= 0 else None

    def total(self, d: str) -> float | None:
        """Total-return level: price grown by the dividend yield since the first date."""
        p = self.price(d)
        if p is None:
            return None
        years = (date.fromisoformat(min(d, self.last_date)) - date.fromisoformat(self.dates[0])).days / 365.25
        return p * math.exp(self.yld * years)


def xirr(flows: list[tuple[str, float]]) -> float | None:
    """Annual money-weighted return. flows: (date, amount), money you put in negative, money out positive."""
    if not flows or all(a >= 0 for _, a in flows) or all(a <= 0 for _, a in flows):
        return None
    t0 = date.fromisoformat(flows[0][0])
    ts = [((date.fromisoformat(d) - t0).days / 365.25, a) for d, a in flows]
    npv = lambda r: sum(a / (1 + r) ** t for t, a in ts)  # noqa: E731
    lo, hi = -0.99, 10.0
    if npv(lo) * npv(hi) > 0:
        return None
    for _ in range(200):
        mid = (lo + hi) / 2
        if npv(lo) * npv(mid) <= 0:
            hi = mid
        else:
            lo = mid
    return round((lo + hi) / 2, 4)


# ---- investments --------------------------------------------------------------------------

def holdings_vs_sp(conn: sqlite3.Connection) -> dict:
    """Each fund you hold vs the S&P 500 since the earliest price your own transactions recorded (≤ ~13 months)."""
    idx = Index(conn)
    held = conn.execute("""
        SELECT h.ticker, MAX(h.security_name) AS name, SUM(h.value) AS value, SUM(h.quantity) AS qty,
               MAX(h.snapshot_date) AS asof, GROUP_CONCAT(DISTINCT h.account_name) AS accounts
        FROM v_holdings_latest h JOIN accounts a ON a.name = h.account_name AND a.institution_name = h.institution
        WHERE a.in_net_worth = 1 AND h.quantity > 0 AND h.value > 0 AND COALESCE(h.is_cash_equivalent, 0) = 0
          AND h.security_type != 'cash'
        GROUP BY h.ticker ORDER BY value DESC""").fetchall()
    since = (date.today() - timedelta(days=400)).isoformat()
    first = {}
    for r in conn.execute("""
            SELECT s.ticker, it.date, ABS(it.amount / it.quantity) AS price FROM investment_transactions it
            JOIN securities s ON s.id = it.security_id
            WHERE it.type IN ('buy', 'sell') AND it.quantity != 0 AND it.amount != 0 AND it.date >= ?
            ORDER BY it.date""", (since,)):
        first.setdefault(r["ticker"], (r["date"], r["price"]))
    rows, total = [], 0.0
    for h in held:
        t, value = h["ticker"] or "", h["value"]
        if CASH_LIKE.search(t):
            continue
        total += value
        row = {"ticker": t, "name": h["name"], "accounts": h["accounts"], "value": round(value, 2)}
        if SP500_FUNDS.search(t) or SP500_FUNDS.search(h["name"] or ""):
            row["is_sp500"] = True
        elif t in first and idx:
            d0, p0 = first[t]
            p1 = value / h["qty"]
            asof = h["asof"] or idx.last_date
            s0, s1 = idx.price(d0), idx.price(asof)
            if s0 and s1 and p0 > 0:
                r_i, r_sp = p1 / p0 - 1, s1 / s0 - 1
                ahead = value - value * (1 + r_sp) / (1 + r_i)
                row.update(since=d0, ret=round(r_i, 4), sp=round(r_sp, 4), diff=round(r_i - r_sp, 4),
                           ahead=round(ahead, 2))
        rows.append(row)
    sp_value = sum(r["value"] for r in rows if r.get("is_sp500"))
    compared = [r for r in rows if "ret" in r]
    return {"rows": rows, "total": round(total, 2), "sp500_value": round(sp_value, 2),
            "sp500_share": round(sp_value / total, 4) if total else None,
            "compared_value": round(sum(r["value"] for r in compared), 2),
            "ahead": round(sum(r["ahead"] for r in compared), 2),
            "uncompared": [r["ticker"] for r in rows if not r.get("is_sp500") and "ret" not in r],
            "sp_last": idx.last_date if idx else None}


def investments_vs_sp(conn: sqlite3.Connection) -> dict | None:
    """Brokerage and IRA balances day by day vs a shadow S&P 500 account that started with the same value
    and received the same deposits and withdrawals. 401(k), HSA and RSU accounts are left out because
    payroll contributions and vests never show up as dated flows. Builds up from the first full balance day."""
    idx = Index(conn)
    emp = str(get_setting(conn, "employer.ticker") or "").upper()
    accts = [r["id"] for r in conn.execute("""
        SELECT a.id FROM accounts a WHERE a.type = 'investment' AND a.in_net_worth = 1 AND a.subtype IN ('brokerage', 'ira', 'roth')
          AND NOT EXISTS (SELECT 1 FROM holdings_snapshots h JOIN securities s ON s.id = h.security_id
                          WHERE h.account_id = a.id AND UPPER(s.ticker) = ? AND h.value > 0.5 * (
                            SELECT SUM(value) FROM holdings_snapshots h2 WHERE h2.account_id = a.id
                              AND h2.snapshot_date = h.snapshot_date))""", (emp,))]
    if not (idx and accts):
        return None
    q = ",".join("?" * len(accts))
    days = conn.execute(f"""SELECT snapshot_date, SUM(current) FROM balance_snapshots WHERE account_id IN ({q})
                            AND source = 'provider' AND snapshot_date <= ?       -- FRED publishes a day or two late
                            GROUP BY snapshot_date HAVING COUNT(DISTINCT account_id) = ?
                            ORDER BY snapshot_date""", (*accts, idx.last_date, len(accts))).fetchall()
    if not days:
        return None
    flows = dict(conn.execute(f"""SELECT date, SUM(-amount) FROM investment_transactions WHERE account_id IN ({q})
                                  AND (type = 'transfer' OR (type = 'cash' AND subtype IN ('deposit', 'contribution', 'withdrawal')))
                                  AND date > ? GROUP BY date""", (*accts, days[0][0])).fetchall())
    units = days[0][1] / idx.total(days[0][0])
    series, added = [], 0.0
    fdates = sorted(flows)
    fi = 0
    for d, v in days:
        while fi < len(fdates) and fdates[fi] <= d:
            units += flows[fdates[fi]] / idx.total(fdates[fi])
            added += flows[fdates[fi]]
            fi += 1
        series.append({"date": d, "actual": round(v, 2), "sp500": round(units * idx.total(d), 2)})
    last = series[-1]
    names = [r[0] for r in conn.execute(f"SELECT name FROM accounts WHERE id IN ({q})", accts)]
    return {"since": days[0][0], "accounts": names, "series": series, "added": round(added, 2),
            "actual": last["actual"], "sp500": last["sp500"], "ahead": round(last["actual"] - last["sp500"], 2)}


# ---- home & rental -------------------------------------------------------------------------

def _add_months(ym: str, n: int) -> str:
    y, m = map(int, ym.split("-"))
    m += n - 1
    return f"{y + m // 12:04d}-{m % 12 + 1:02d}"


def _month_range(spec: str) -> list[str]:
    """'2024-03' or '2024-01:2024-12' -> list of months."""
    a, _, b = str(spec).partition(":")
    a, b = a.strip()[:7], (b.strip() or a.strip())[:7]
    out = [a]
    while out[-1] < b:
        out.append(_add_months(out[-1], 1))
    return out


def property_vs_sp(conn: sqlite3.Connection) -> dict | None:
    """Every dated dollar into or out of the home/rental vs the same dollars in the S&P 500 (total return).
    Purchase (price + closing) at home.purchase_month; remodel spread over home.improvements_month (a month or
    'YYYY-MM:YYYY-MM'); a mortgage taken after the purchase counts as cash coming back out; then every rental
    transaction (mortgage, costs, revenue) as it happened. Today: estimated equity (value − mortgage)."""
    idx, terms = Index(conn), home.loan_terms(conn)
    price = get_setting(conn, "home.purchase_price")
    values = home.home_values(conn)
    if not (idx and terms and price and values):
        return None
    g = lambda k, d=0.0: float(get_setting(conn, k) or d)  # noqa: E731
    loan_m = _add_months(str(terms["first_payment"])[:7], -2)
    buy_m = str(get_setting(conn, "home.purchase_month") or loan_m)[:7]
    start = str(get_setting(conn, "rental.start_month") or buy_m)[:7]
    imp_spec = get_setting(conn, "home.improvements_month")
    if not imp_spec:                                # assume paid halfway between purchase and the first guest
        y0, m0 = map(int, buy_m.split("-"))
        y1, m1 = map(int, start.split("-"))
        imp_spec = _add_months(buy_m, ((y1 - y0) * 12 + m1 - m0) // 2)
    imp_months = _month_range(imp_spec)
    cost = float(price) + g("home.closing_costs")
    flows = [(buy_m + "-01", -cost)]
    if loan_m > buy_m:                              # mortgage taken later (e.g. to repay a credit line): cash back out
        flows.append((loan_m + "-01", terms["principal"]))
    else:
        flows[0] = (buy_m + "-01", -(cost - terms["principal"]))
    improvements = g("home.improvements")
    flows += [(m + "-15", -improvements / len(imp_months)) for m in imp_months if improvements]
    flows += [(r[0], r[1]) for r in conn.execute("""
        SELECT date, amount FROM v_transactions WHERE scope = 'rental' AND date >= ?
          AND (category_group != 'Excluded' OR category = 'Remodel') ORDER BY date""", (buy_m + "-01",))]
    flows.sort()
    today = date.today().isoformat()
    vmap, anchor_m = dict(values), values[0][0]
    hidx = dict(conn.execute("SELECT month, value FROM home_index WHERE region=?", (home._zip(conn),)).fetchall())

    def value(ym):
        if ym >= anchor_m:
            return vmap.get(ym) or values[-1][1]
        if ym in hidx and buy_m in hidx:            # before the appraisal: purchase price moved with the index + remodel paid
            done = sum(improvements / len(imp_months) for m in imp_months if m <= ym)
            return float(price) * hidx[ym] / hidx[buy_m] + done
        return None

    def equity(ym):
        v = value(ym)
        if v is None:
            return None
        return v - (home.balance_on(terms, ym) if ym >= loan_m else 0.0)

    units = 0.0
    series, cum_in, fi = [], 0.0, 0
    m = buy_m
    while m <= today[:7]:
        end = min(today, f"{_add_months(m, 1)}-01")
        while fi < len(flows) and flows[fi][0] < end:
            d, a = flows[fi]
            units += -a / idx.total(d)
            cum_in += -a
            fi += 1
        e = equity(m)
        series.append({"month": m, "put_in": round(cum_in, 2), "equity": round(e, 2) if e is not None else None,
                       "sp500": round(units * idx.total(min(end, idx.last_date)), 2)})
        m = _add_months(m, 1)
    now_eq, now_sp = series[-1]["equity"], series[-1]["sp500"]
    put_in = -sum(a for _, a in flows if a < 0)
    taken = sum(a for _, a in flows if a > 0)
    mon = lambda ym: date.fromisoformat(ym + "-01").strftime("%b %Y")  # noqa: E731
    imp_label = mon(imp_months[0]) if len(imp_months) == 1 else (
        f"{mon(imp_months[0])[:3]}–{mon(imp_months[-1])}" if imp_months[0][:4] == imp_months[-1][:4]
        else f"{mon(imp_months[0])}–{mon(imp_months[-1])}")
    return {"since": buy_m, "improvements": imp_label,
            "loan_month": loan_m if loan_m > buy_m else None,
            "assumed_improvements_month": not get_setting(conn, "home.improvements_month"),
            "assumed_purchase_month": not get_setting(conn, "home.purchase_month"),
            "put_in": round(put_in, 2), "taken_out": round(taken, 2), "net_in": round(put_in - taken, 2),
            "equity": now_eq, "sp500": now_sp, "ahead": round(now_eq - now_sp, 2),
            "irr": xirr(flows + [(today, now_eq)]), "sp_irr": xirr(flows + [(today, now_sp)]),
            "series": series, "yield": idx.yld}
