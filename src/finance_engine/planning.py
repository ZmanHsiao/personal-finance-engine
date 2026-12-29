"""Decision-oriented numbers for the dashboard (and for Claude via `query`/`describe_data`).

Each function answers one question:
  savings_tracker  - am I moving my target into savings/investments every month?
  month_check      - this month so far vs the targets: month-end forecast and what to do
  bills            - what recurring bills are coming, and what do they cost per year?
  goals            - financial-independence and loan-payoff progress
  allocation       - what my investments are, vs a target mix
  growth           - how much of the change in my investments is my money vs the market
  taxes            - contribution room, losses to harvest, refunds
  rental           - the rental as a business: P&L with mortgage split, platforms, equity, Schedule E
  cards            - which card I use for what, and the rewards I'm leaving on the table

Personal targets live in the db (`fin set key value`, or the MCP `set_setting` tool); see SETTINGS.
"""

from __future__ import annotations

import re
import sqlite3
import statistics
from datetime import date, timedelta

from . import property as home
from . import stays
from .db import get_setting

# key -> (default, what it means). Personal numbers (home, loans) have no default and are never in git.
SETTINGS: dict[str, tuple] = {
    "savings.monthly_target": (4500, "Money to move into savings/investments each month ($)"),
    "fi.multiple": (25, "Financial-independence goal = this × yearly personal spending (25 = the 4% rule)"),
    "target.us_stocks": (0.65, "Target share of investments in US stock funds"),
    "target.international": (0.20, "Target share in international stock funds"),
    "target.employer": (0.10, "Target maximum in your employer's stock (vested)"),
    "employer.ticker": (None, "Your employer's stock ticker, so its shares are tracked as employer stock"),
    "target.speculative": (0.05, "Target maximum in speculative positions"),
    "target.bonds_cash": (0.0, "Target share in bonds and cash"),
    "contrib.401k_ytd": (None, "Your 401(k) contributions so far this year (from your pay stub)"),
    "contrib.ira_ytd": (None, "Roth/backdoor IRA contributions this year, if not visible in Schwab/Fidelity data"),
    "home.zip": (None, "ZIP code used for the home price index"),
    "home.anchor_value": (None, "A known valuation of the home ($), e.g. an appraisal"),
    "home.anchor_month": (None, "Month of that valuation (YYYY-MM)"),
    "home.purchase_price": (None, "What you paid for the home ($)"),
    "home.purchase_month": (None, "Month you bought the home (YYYY-MM); default: 2 months before the first mortgage payment"),
    "home.improvements_month": (None, "Month the remodel was mostly paid (YYYY-MM); default: halfway to the rental's start"),
    "benchmark.sp500_yield": (1.3, "S&P 500 dividend yield (%) added to FRED's price index for total-return comparisons"),
    "home.closing_costs": (None, "Closing costs when you bought the home ($); part of its depreciable basis"),
    "home.improvements": (None, "Remodel / capital improvements before renting it out ($)"),
    "home.land_share": (0.5, "Share of the purchase price that is land, which isn't depreciable (county assessor shows it)"),
    "rental.depreciation_years": (39, "Recovery period: 39 for a short-term rental (avg stay ≤30 days), 27.5 for long-term"),
    "mortgage.principal": (None, "Original mortgage amount ($)"),
    "mortgage.rate": (None, "Mortgage interest rate (%, e.g. 6.5)"),
    "mortgage.term_months": (360, "Mortgage term in months"),
    "mortgage.first_payment": (None, "Month of the first mortgage payment (YYYY-MM)"),
    "partner.rent_share": (0, "Share of the rent your partner pays you back (0.5 = half)"),
    "partner.since": (None, "First month (YYYY-MM) of that arrangement; earlier months count actual cash"),
    "rental.start_month": (None, "First month the rental operated normally (YYYY-MM); setup months before it are left out"),
    "rental.books_url": (None, "Link to the rental's own books (e.g. a shared spreadsheet), shown on the rental review page"),
    "rental.owner_share": (None, "Your share of the rental business (0.5 = run 50/50 with a co-owner)"),
    "rental.ltr_rent": (None, "Market rent for the house on a 12-month lease ($/month), for the keep-or-change comparison"),
    "rental.mtr_rent": (None, "Market rent for the house furnished, 30+ day stays ($/month), for the same comparison"),
    "rental.hours": (None, "Hours spent running the rental so far this year (material participation is about hours)"),
    "rental.plan_year": (None, "Year the rental plan below is for (YYYY)"),
    "rental.plan_revenue": (None, "Planned rental revenue (payouts) for that year ($)"),
    "rental.plan_nights": (None, "Planned booked nights for that year"),
    "rental.plan_operating": (None, "Planned operating costs for that year, excluding the mortgage ($)"),
    "home.sell_cost_pct": (0.07, "Cost to sell the home as a share of its price (agent, excise tax, closing)"),
    "tax.marginal_rate": (None, "Your federal marginal income-tax rate (e.g. 0.32), to value deductions"),
    "autoloan.balance": (None, "Auto loan balance ($) on autoloan.as_of"),
    "autoloan.rate": (None, "Auto loan interest rate (%)"),
    "autoloan.as_of": (None, "Date of that balance (YYYY-MM-DD)"),
    "rsu.unvested_match": ("rsu", "Investment accounts whose name matches this hold unvested stock: shown, not counted"),
    "card.<last4>": (None, "Card product for rewards math: " + ", ".join(
        ["sapphire_preferred", "sapphire_reserve", "freedom_unlimited", "freedom_flex", "hyatt",
         "amex_blue_business_plus", "amex_blue_business_cash"])),
}

LIMITS = {2026: {"401k": 24500, "ira": 7500, "hsa_self": 4400, "hsa_family": 8750},
          2025: {"401k": 23500, "ira": 7000, "hsa_self": 4300, "hsa_family": 8550}}

# Public tickers only. Anything unlisted falls back on the security type.
ASSET_CLASS = {
    "us_stocks": {"VOO", "VTI", "QQQ", "QQQM", "SCHD", "XLF", "FMAG", "SPY", "IVV", "SCHB", "SCHX", "ITOT", "VUG", "VTV",
                  "FXAIX", "FSKAX", "FZROX"},
    "international": {"VXUS", "VEA", "VWO", "IXUS", "WLDR", "FTIHX", "FZILX", "SCHF", "VT"},
    "speculative": {"IONQ", "QTUM", "WQTM", "SPCX", "ARKK", "RGTI", "QBTS"},
    "bonds_cash": {"BND", "AGG", "SGOV", "BIL", "SWVXX", "SPAXX", "FDRXX", "VMFXX"},
}
CLASS_LABEL = {"us_stocks": "US stocks", "international": "International stocks", "employer": "Employer stock",
               "speculative": "Speculative", "bonds_cash": "Bonds & cash", "other_stocks": "Other individual stocks",
               "not_itemized": "Not itemized (no holdings detail)"}

# Rewards per $ by product and category (points ≈ 1¢). Rotating 5% categories ignored.
CARD_PRODUCTS = {
    "sapphire_preferred": ("Chase Sapphire Preferred", {"Dining": 3, "Travel": 2, "Subscriptions": 3, "_": 1}),
    "sapphire_reserve": ("Chase Sapphire Reserve", {"Dining": 3, "Travel": 4, "_": 1}),
    "freedom_unlimited": ("Chase Freedom Unlimited", {"Dining": 3, "Health": 3, "_": 1.5}),
    "freedom_flex": ("Chase Freedom Flex", {"Dining": 3, "Health": 3, "_": 1}),
    "hyatt": ("World of Hyatt", {"Dining": 2, "Fitness": 2, "Transportation": 2, "Rideshare & Delivery": 2, "_": 1}),
    "amex_blue_business_plus": ("Amex Blue Business Plus", {"_": 2}),
    "amex_blue_business_cash": ("Amex Blue Business Cash", {"_": 2}),
}

PLATFORMS = [("Airbnb", r"airbnb"), ("VRBO", r"homeaway|vrbo")]
SCHEDULE_E = [  # (line, rental category / merchant regex) — first match wins
    ("Cleaning & maintenance", r"clean|housekeep|turno|maint|repair|plumb|electric|handyman|pest|lawn|landscap"),
    ("Legal, licenses & fees", r"secretary of state|license|permit|legal|cpa|tax prep"),
    ("Utilities", r"^Utilities$"),
    ("Supplies & furnishings", r"^(Shopping|Home|Electronics|Groceries)$"),
    ("Other (subscriptions, photos, misc.)", r".*"),
]


def _rows(conn, sql, *a):
    return [dict(r) for r in conn.execute(sql, a).fetchall()]


def _one(conn, sql, *a):
    r = conn.execute(sql, a).fetchone()
    return r[0] if r and r[0] is not None else 0.0


def setting(conn, key):
    default = SETTINGS.get(key, (None,))[0]
    v = get_setting(conn, key, default)
    return default if v is None else v


def _month(d: date) -> str:
    return d.strftime("%Y-%m")


def _add_months(d: date, n: int) -> date:
    m = d.month - 1 + n
    y, m = d.year + m // 12, m % 12 + 1
    last = (date(y + m // 12, m % 12 + 1, 1) - timedelta(days=1)).day
    return date(y, m, min(d.day, last))


# ---- savings ---------------------------------------------------------------------------------

def saved_by_month(conn) -> dict[str, float]:
    """Money moved out of the bank into investments, plus net deposits into savings accounts."""
    rows = conn.execute("""
        SELECT month, ROUND(SUM(CASE WHEN category = 'Investment Transfer' AND account_type = 'depository'
                                          AND account_subtype != 'savings' THEN -amount
                                     WHEN account_subtype = 'savings' AND category IN ('Transfer', 'Investment Transfer')
                                          THEN amount ELSE 0 END), 2)
        FROM v_transactions GROUP BY month""").fetchall()
    return {m: v for m, v in rows}


def savings_tracker(conn) -> dict:
    target = float(setting(conn, "savings.monthly_target"))
    today, saved = date.today(), saved_by_month(conn)
    cur = _month(today)
    months = [_month(_add_months(today.replace(day=1), -i)) for i in range(12, -1, -1)]
    series = [{"month": m, "saved": round(saved.get(m, 0.0), 2)} for m in months]
    full = [s for s in series if s["month"] < cur]
    streak = 0
    for s in reversed(full):
        if s["saved"] < target:
            break
        streak += 1
    ytd = [s for s in series if s["month"].startswith(str(today.year))]
    return {"target": target, "months": series, "this_month": saved.get(cur, 0.0),
            "streak": streak, "hit_12m": sum(1 for s in full[-12:] if s["saved"] >= target),
            "avg_12m": round(statistics.mean([s["saved"] for s in full[-12:]]), 2) if full else 0,
            "ytd": round(sum(s["saved"] for s in ytd), 2), "ytd_target": target * today.month,
            "year_target": target * 12}


# ---- cash until payday & bills ---------------------------------------------------------------

def next_payday(conn) -> date | None:
    days = [date.fromisoformat(d) for (d,) in conn.execute(
        "SELECT date FROM v_transactions WHERE category = 'Paycheck' AND income >= 1000 ORDER BY date DESC LIMIT 6")]
    if not days:
        return None
    gaps = [(a - b).days for a, b in zip(days, days[1:])]
    gap = statistics.median(gaps) if gaps else 30
    nxt = _add_months(days[0], 1) if 26 <= gap <= 33 else days[0] + timedelta(days=round(gap))
    while nxt < date.today():
        nxt = _add_months(nxt, 1) if 26 <= gap <= 33 else nxt + timedelta(days=round(gap))
    return nxt


def bills(conn) -> list[dict]:
    rows = _rows(conn, """SELECT merchant, category, cadence, last_amount, previous_amount, price_changed_on,
                                 annualized_cost, last_date, next_expected
                          FROM v_recurring WHERE status = 'active'
                            AND (next_expected IS NULL OR next_expected >= date('now', 'localtime', '-20 day'))
                          ORDER BY next_expected""")
    rental = re.compile(r"mortgage", re.I)
    for r in rows:
        r["book"] = "rental" if rental.search(r["merchant"] or "") else "personal"
        r["price_change"] = (round(r["last_amount"] - r["previous_amount"], 2)
                             if r["previous_amount"] and r["last_amount"] > r["previous_amount"] else None)
    return rows


# expense lines, split into fixed (same every month, contractually owed) and variable (you choose them)
FIXED_GROUPS = [("Insurance (car, renters)", {"Insurance"}),
                ("Internet & subscriptions", {"Utilities", "Subscriptions"})]
VAR_GROUPS = [("Food & drink", {"Groceries", "Dining", "Coffee", "Bars & Alcohol"}),
              ("Car: charging, tolls, transit", {"Auto", "Transportation"}),
              ("Travel", {"Travel"}),
              ("Shopping & home", {"Shopping", "Home", "Electronics"})]
REV_KEYS = ["Salary", "Rental revenue", "From partner (shared costs)", "Tax refunds", "Other income"]
FIXED_KEYS = ["Rent & housing", "Home mortgage interest", "Home property tax & insurance (escrow)", "Home mortgage payments",
              "Rental mortgage interest", "Rental property tax & insurance (escrow)",
              "Rental mortgage payments", "Car loan", *[g for g, _ in FIXED_GROUPS]]
VAR_KEYS = ["Rental operating & furnishing", "Paid to partner (shared costs)", *[g for g, _ in VAR_GROUPS],
            "Everything else", "Paid to unlinked cards"]
EXP_KEYS = FIXED_KEYS + VAR_KEYS


def _pnl_month(rows, sched) -> dict:
    """One month of the household as a business (cash basis), plus where the profit went."""
    t: dict[str, float] = {}
    mortgage = home_mortgage = 0.0      # the loan in settings is the rental's if its payments are rental-scoped, else your home's

    def add(k, v):
        t[k] = t.get(k, 0.0) + v

    for r in rows:
        sc, g, c, a = r["scope"], r["grp"], r["category"], r["amount"]
        if c in ("Remodel", "Unidentified Transfer", "Investment Transfer"):
            add(c, a)
        elif c == "Credit Card Payment":          # linked cards net to ~0; what's left paid cards we can't see
            add("Paid to unlinked cards", a)
        elif g == "Income":
            add("Salary" if c == "Paycheck" else "Tax refunds" if c == "Tax Refund"
                else "Rental revenue" if sc == "rental" else "Other income", a)
        elif c == "Household Share":
            add("From partner (shared costs)" if a > 0 else "Paid to partner (shared costs)", a)
        elif c == "Housing" and sc == "rental":
            mortgage += a
        elif c == "Housing" and r["merchant"] == "Mortgage":
            home_mortgage += a
        elif c == "Housing":
            add("Rent & housing", a)
        elif sc == "rental":
            add("Rental operating & furnishing", a)
        elif c == "Auto" and re.search(r"\bloan\b", f"{r['merchant']} {r['description']}", re.I):
            add("Car loan", a)
        else:
            add(next((name for name, cats in FIXED_GROUPS + VAR_GROUPS if c in cats), "Everything else"), a)
    principal = 0.0                     # principal is savings held in the house, not an expense
    for paid, who in ((mortgage, "Rental"), (home_mortgage, "Home")):
        if sched and paid < 0 and not principal:
            principal = sched.principal
            add(f"{who} mortgage interest", -sched.interest)
            add(f"{who} property tax & insurance (escrow)", paid + sched.interest + principal)
        elif paid:
            add(f"{who} mortgage payments", paid)
    revenue = sum(t.get(k, 0) for k in REV_KEYS)
    expenses = sum(t.get(k, 0) for k in EXP_KEYS)
    profit = revenue + expenses
    brokerage = -t.get("Investment Transfer", 0)
    other_out = -(t.get("Remodel", 0) + t.get("Unidentified Transfer", 0))
    return {"items": t, "revenue": revenue, "expenses": expenses, "fixed": sum(t.get(k, 0) for k in FIXED_KEYS),
            "variable": sum(t.get(k, 0) for k in VAR_KEYS), "profit": profit, "brokerage": brokerage,
            "equity": principal, "other_out": other_out, "cash": profit - brokerage - principal - other_out}


def _statement(conn, by: dict, months: list[str], cur: str) -> dict:
    """Monthly income statement: line items x months (oldest first, then this month so far) + 12-month average."""
    cols = months + [cur]
    full = len(months)
    rows = []

    def put(kind, line, vals, avg=None):
        v = {m: round(vals[m], 2) if vals.get(m) is not None else None for m in cols}
        if avg is None:
            avg = sum(v[m] or 0 for m in months) / full
        rows.append({"kind": kind, "line": line, "v": v, "avg": round(avg, 2) if avg is not None else None})

    def ratio(num, den):
        v = {m: (num(m) / den(m) if den(m) > 0 else None) for m in cols}
        tot_d = sum(den(m) for m in months)
        put("ratio", "", v, sum(num(m) for m in months) / tot_d if tot_d > 0 else None)

    def items(keys):
        for k in keys:
            if any(abs(by[m]["items"].get(k, 0)) >= 1 for m in cols):
                put("item", k, {m: by[m]["items"].get(k, 0) for m in cols})

    rows.append({"kind": "head", "line": "Revenue"})
    items(REV_KEYS)
    put("total", "Total revenue", {m: by[m]["revenue"] for m in cols})
    rows.append({"kind": "head", "line": "Expenses"})
    for sub, keys, k in (("Fixed (the same every month)", FIXED_KEYS, "fixed"), ("Variable (you choose these)", VAR_KEYS, "variable")):
        rows.append({"kind": "sub", "line": sub})
        items(keys)
        put("subtotal", f"Total {k}", {m: by[m][k] for m in cols})
    put("total", "Total expenses", {m: by[m]["expenses"] for m in cols})
    put("profit", "Profit", {m: by[m]["profit"] for m in cols})
    ratio(lambda m: by[m]["profit"], lambda m: by[m]["revenue"])
    rows[-1]["line"] = "Profit margin (share of revenue kept)"
    rows.append({"kind": "head", "line": "Where the profit went"})
    for k, line in (("brokerage", "Brokerage"), ("equity", "Home equity (mortgage principal)"),
                    ("other_out", "Other transfers out"), ("cash", "Cash after card balances (+ added, − used)")):
        if any(abs(by[m][k]) >= 1 for m in cols):
            put("item", line, {m: by[m][k] for m in cols})
    ratio(lambda m: by[m]["brokerage"] + by[m]["equity"], lambda m: by[m]["profit"])
    rows[-1]["line"] = "Put to work (brokerage + equity ÷ profit)"
    # net worth bridge: profit is growth from running the household; the rest is markets, payroll savings, home value
    nw = dict(conn.execute("SELECT date, net_worth FROM v_net_worth_daily WHERE is_complete = 1").fetchall())
    latest = max(nw) if nw else None
    def month_end(m):
        y, mo = map(int, m.split("-"))
        return (date(y + mo // 12, mo % 12 + 1, 1) - timedelta(days=1)).isoformat()
    change = {}
    for m in cols:
        prev_end = (date.fromisoformat(m + "-01") - timedelta(days=1)).isoformat()
        end = latest if m == cur else month_end(m)
        if prev_end in nw and end in nw:
            change[m] = nw[end] - nw[prev_end]
    if change:
        rows.append({"kind": "head", "line": "Net worth"})
        put("item", "Markets, 401(k)/RSU/HSA payroll, home value", {m: change[m] - by[m]["profit"] for m in change}, None)
        put("total", "Net worth change", change, None)
    return {"months": cols, "current": cur, "rows": rows}


def money_flow(conn) -> dict:
    """Each month's profit (the household as a business, cash basis) and where it went: brokerage,
    home equity, other transfers out, or cash. Plus the recent line items and a typical month vs the target."""
    today = date.today()
    cur = _month(today)
    months = [_month(_add_months(today.replace(day=1), -i)) for i in range(12, 0, -1)]
    rows = conn.execute("""SELECT scope, category_group AS grp, category, month, amount, merchant, description FROM v_transactions
                           WHERE account_type IN ('depository', 'credit') AND month >= ? AND month <= ?
                             AND (category_group != 'Excluded' OR category IN
                                  ('Remodel', 'Unidentified Transfer', 'Investment Transfer', 'Credit Card Payment'))""",
                        (months[0], cur)).fetchall()
    terms = home.loan_terms(conn)
    sched = {p.month: p for p in home.schedule(terms)} if terms else {}
    by = {m: _pnl_month([r for r in rows if r["month"] == m], sched.get(m)) for m in months + [cur]}
    r2 = lambda v: round(v, 2)  # noqa: E731
    statement = _statement(conn, by, months, cur)
    monthly = [{"month": m, **{k: r2(by[m][k]) for k in ("revenue", "expenses", "profit", "brokerage", "equity",
                                                         "other_out", "cash")},
                "put_to_work": r2((by[m]["brokerage"] + by[m]["equity"]) / by[m]["profit"]) if by[m]["profit"] > 0 else None}
               for m in reversed(months)]
    # recent line items (last 3 full months, per month) - the business view that matters for today
    recent = months[-3:]
    avg = lambda k: sum(by[m]["items"].get(k, 0) for m in recent) / len(recent)  # noqa: E731
    pnl = {"months": recent,
           "revenue_lines": [{"line": k, "monthly": r2(avg(k))} for k in REV_KEYS if abs(avg(k)) >= 1],
           "fixed_lines": [{"line": k, "monthly": r2(avg(k))} for k in FIXED_KEYS if abs(avg(k)) >= 1],
           "variable_lines": [{"line": k, "monthly": r2(avg(k))} for k in VAR_KEYS if abs(avg(k)) >= 1]}
    for k in ("revenue", "expenses", "fixed", "variable", "profit", "brokerage", "equity", "other_out", "cash"):
        pnl[k] = r2(sum(by[m][k] for m in recent) / len(recent))
    # one paycheck now (last 3 months' average), for the month-end forecast
    pay_now = _one(conn, "SELECT SUM(income) FROM v_transactions WHERE category = 'Paycheck' AND month IN (?,?,?)",
                   *recent) / 3
    # is the profit put to work?
    checks = []
    idle = [x for x in monthly if x["brokerage"] < 1 and x["profit"] > 1000]
    if idle:
        checks.append(f"{len(idle)} of the last 12 months moved nothing to the brokerage while earning a profit "
                      f"(${sum(x['profit'] for x in idle):,.0f} of profit in those months stayed in checking at first). "
                      "A fixed automatic transfer the day after payday keeps every month invested.")
    if pnl["profit"] > 0:
        checks.append(f"Last 3 months: {(pnl['brokerage'] + pnl['equity']) / pnl['profit']:.0%} of profit went to the "
                      f"brokerage or home equity (${pnl['brokerage'] + pnl['equity']:,.0f} of ${pnl['profit']:,.0f}/month).")
    refund = sum(by[m]["items"].get("Tax refunds", 0) for m in months) / 12
    if refund > 200:
        checks.append(f"Tax refunds averaged ${refund:,.0f}/month: money withheld all year and returned late. "
                      "A W-4 adjustment would invest it each month instead.")
    return {"statement": statement, "monthly": monthly, "recent": pnl, "checks": checks,
            "paycheck": r2(pay_now)}


def _months_to(start: float, monthly: float, goal: float, real: float = 0.06) -> int | None:
    g, v = (1 + real) ** (1 / 12), start
    for m in range(1201):
        if v >= goal:
            return m
        v = v * g + monthly
    return None


def budget_plan(conn, flow: dict | None = None) -> dict:
    """Do the budgets leave the savings target? A typical month (12-month average profit, tax refunds left out:
    they aren't steady) with spending in budgeted categories swapped for the budgets themselves: yearly ones
    count at 1/12 a month."""
    flow = flow or money_flow(conn)
    months = [m["month"] for m in flow["monthly"]]
    refund = sum(v for r in flow["statement"]["rows"] if r["kind"] == "item" and r["line"] == "Tax refunds"
                 for m, v in r["v"].items() if m in months) / len(months)
    profit = sum(m["profit"] for m in flow["monthly"]) / len(months) - refund
    actual = _one(conn, """SELECT SUM(spend) FROM v_transactions WHERE scope = 'personal' AND month >= ? AND month <= ?
                           AND (category IN (SELECT category FROM budgets)
                                OR (category_group IN ('Lifestyle', 'Uncategorized', 'Financial')
                                    AND EXISTS (SELECT 1 FROM budgets WHERE category = 'Misc')))""",
                  min(months), max(months)) / len(months)
    monthly = _one(conn, "SELECT SUM(monthly_limit) FROM budgets WHERE period = 'month'")
    yearly = _one(conn, "SELECT SUM(monthly_limit) FROM budgets WHERE period = 'year'")
    target = float(setting(conn, "savings.monthly_target") or 0)
    saves = profit + actual - monthly - yearly / 12
    return {"profit": round(profit, 2), "refund": round(refund, 2), "budgeted_actual": round(actual, 2), "monthly": round(monthly, 2),
            "yearly": round(yearly, 2), "saves": round(saves, 2), "target": target, "spare": round(saves - target, 2),
            "yearly_room": round(max(0.0, yearly + (saves - target) * 12), -2),
            "short_without_yearly": round(max(0.0, target - saves - yearly / 12), 2)}


def month_check(conn, flow: dict | None = None, saver: dict | None = None) -> dict:
    """This month so far against the targets: a month-end forecast (what's left to arrive and to pay,
    at your usual amounts), how much cash there is to invest, whether the budgets leave the target, and what to do."""
    today = date.today()
    flow, saver = flow or money_flow(conn), saver or savings_tracker(conn)
    S = flow["statement"]
    cur, full = S["current"], [m for m in S["months"] if m != S["current"]]
    end = _add_months(today.replace(day=1), 1) - timedelta(days=1)
    left = (end.day - today.day + 1) / end.day                       # share of the month still to come
    payday = next_payday(conn)
    pay_due = bool(payday and payday <= end)
    lines, group = [], None
    for r in S["rows"]:
        if r["kind"] in ("head", "sub"):
            group = {"Revenue": "revenue", "Fixed (the same every month)": "fixed",
                     "Variable (you choose these)": "variable"}.get(r["line"], None if r["kind"] == "head" else group)
            continue
        if r["kind"] != "item" or not group:
            continue
        got, usual = r["v"].get(cur) or 0.0, r["avg"] or 0.0
        regular = sum(1 for m in full if abs(r["v"].get(m) or 0) >= 1) >= 8
        if r["line"] == "Salary":                                    # one paycheck a month: due or not
            usual = flow["paycheck"] or usual
            rest = usual if pay_due and got < 0.7 * usual else 0.0
        elif group in ("revenue", "fixed"):                           # arrives / is billed once a month
            rest = usual - got if regular and abs(got) < 0.7 * abs(usual) else 0.0
        else:                                                         # spent through the month, at your usual pace
            rest = -min(abs(usual) * left, max(0.0, abs(usual) - abs(got)))
        rest = round(rest, 2)
        if abs(got) >= 1 or abs(rest) >= 1 or abs(usual) >= 50:
            lines.append({"line": r["line"], "group": group, "so_far": round(got, 2), "rest": rest,
                          "forecast": round(got + rest, 2), "usual": round(usual, 2), "regular": regular})
    tot = lambda g, k: round(sum(x[k] for x in lines if x["group"] == g), 2)  # noqa: E731
    groups = {g: {k: tot(g, k) for k in ("so_far", "rest", "forecast", "usual")} for g in ("revenue", "fixed", "variable")}
    profit = {k: round(groups["revenue"][k] + groups["fixed"][k] + groups["variable"][k], 2)
              for k in ("so_far", "rest", "forecast", "usual")}
    # cash at month end (after card balances): all of it can be invested
    fi, cash_now = goals(conn)[0], investable(conn)["net_cash"]
    cash_end = round(cash_now + profit["rest"], 2)
    target, moved = saver["target"], saver["this_month"]
    to_move = max(0.0, target - moved)
    can_invest = max(0.0, (cash_end // 100) * 100)
    plan = budget_plan(conn, flow)
    invest = min(to_move, can_invest)
    worst = sorted((x for x in lines if x["regular"] and x["forecast"] - x["usual"] < -300), key=lambda x: x["forecast"] - x["usual"])
    budgets = _rows(conn, "SELECT * FROM v_budget_status ORDER BY monthly_limit DESC")
    over = [b for b in budgets if b["status"] == "over"]
    pace = [b for b in budgets if b["status"] == "on_pace_to_exceed"]
    upcoming = [b for b in bills(conn) if b["next_expected"] and today.isoformat() <= b["next_expected"] <= end.isoformat()
                and b["last_date"] < b["next_expected"]]
    m_ = lambda v: f"${abs(v):,.0f}"  # noqa: E731
    # status per target: good / watch / behind
    score = []
    if moved >= target:
        score.append(("Save & invest", "good", f"{m_(moved)} moved", f"Target of {m_(target)} met"))
    else:
        st = "good" if invest >= to_move else "behind"
        score.append(("Save & invest", st, f"{m_(moved)} of {m_(target)}",
                      f"About {m_(moved + invest)} is possible this month" + (" after payday" if pay_due else "")))
    score.append(("Month profit", "good" if profit["forecast"] >= 0.8 * profit["usual"] else
                  "watch" if profit["forecast"] > 0 else "behind",
                  f"{'-' if profit['forecast'] < 0 else ''}{m_(profit['forecast'])} forecast", f"Usual month {m_(profit['usual'])}"))
    score.append(("Budgets vs goal", "good" if plan["spare"] >= 0 else "behind", f"{m_(plan['saves'])} a month",
                  f"What a typical month saves if you keep to every budget · goal {m_(target)}"))
    # what to do, most important first
    todo = []
    short = lambda x: x["line"].split(" (")[0].lower()  # noqa: E731
    why = "; ".join(f"{short(x)} {m_(x['forecast'])} vs usual {m_(x['usual'])}" for x in worst[:2])
    if moved < target:
        when = f"After payday ({payday.strftime('%b %-d')})" if pay_due else "This month"
        if invest >= to_move:
            todo.append({"tone": "good", "title": f"{when}, move {m_(to_move)} to the brokerage",
                         "detail": f"That meets the {m_(target)} target and still leaves {m_(cash_end - to_move)} in cash at month end."
                                   + (f" {m_(can_invest - to_move)} more could go too." if can_invest - to_move >= 500 else "")})
        elif invest > 0:
            todo.append({"tone": "warn", "title": f"{when}, move {m_(invest)} to the brokerage, not the full {m_(to_move)}",
                         "detail": f"Month-end cash is heading for only {m_(cash_end)} after card balances."
                                   + (f" Behind the shortfall: {why}." if why else "")})
        else:
            todo.append({"tone": "alert", "title": "Nothing to invest this month",
                         "detail": f"Month-end cash is heading for {m_(cash_end)} after card balances."
                                   + (f" Behind it: {why}." if why else "")})
    if over:
        todo.append({"tone": "alert", "title": "Already over budget: " + ", ".join(b["category"].lower() for b in over),
                     "detail": ", ".join(f"{b['category']} {m_(b['spent'])} of {m_(b['monthly_limit'])}" for b in over)
                               + ". Anything more in these adds to the overage, so hold off until next month."})
    if pace:
        todo.append({"tone": "warn", "title": "Slow down on " + ", ".join(b["category"].lower() for b in pace),
                     "detail": "; ".join(f"{b['category']} is on pace for {m_(b['projected_month_end'])} vs {m_(b['monthly_limit'])}"
                                         for b in pace) + "."})
    for y in _rows(conn, "SELECT * FROM v_budget_yearly WHERE status != 'ok'"):
        todo.append({"tone": "warn" if y["status"] == "near" else "alert",
                     "title": f"{y['category']}: {m_(y['spent'])} of the {m_(y['yearly_limit'])} yearly budget used",
                     "detail": (f"{m_(-y['remaining'])} over for {today.year}. " if y["remaining"] < 0 else f"{m_(y['remaining'])} left for {today.year}. ")
                               + "Plan the next one against next year's budget, or raise it if this is the real cost."})
    if upcoming:
        todo.append({"tone": "info", "title": f"{m_(sum(b['last_amount'] for b in upcoming))} of bills still to come",
                     "detail": ", ".join(f"{b['merchant']} {m_(b['last_amount'])} ({date.fromisoformat(b['next_expected']).strftime('%b %-d')})"
                                         for b in upcoming) + ". Already counted in the forecast."})
    if plan["spare"] < 0:
        todo.append({"tone": "warn", "title": f"Even kept to, your budgets leave {m_(plan['spare'])} a month less than the {m_(target)} target",
                     "detail": f"A typical month saves {m_(plan['saves'])}. " + (
                         f"Cutting the yearly budgets to about {m_(plan['yearly_room'])} in all would close it." if plan["yearly_room"] > 0 else
                         f"Even with no yearly budgets it would be {m_(plan['short_without_yearly'])} short, so the gap is in costs "
                         "outside the budgets (rent, the rental, the car, payments to your partner) or the target itself.")})
    sign = lambda v: ("-" if v < 0 else "") + m_(v)  # noqa: E731
    headline = (f"Heading for a {m_(profit['forecast'])} {'loss' if profit['forecast'] < 0 else 'profit'} this month vs a usual {sign(profit['usual'])} profit"
                + (f", mainly {short(worst[0])} ({m_(worst[0]['forecast'])} vs {m_(worst[0]['usual'])} usually)" if worst else "")
                + ". " + ("Saving target met." if moved >= target else
                          f"You can invest {m_(invest)} of the {m_(to_move)} target" + (" after payday" if pay_due else "")
                          + "." if invest else "Nothing is left to invest this month."))
    # the long run: when this pace gets you to financial independence (6% after inflation, like the projection)
    pace_m, plan_m = _months_to(fi["current"], saver["avg_12m"], fi["target"]), _months_to(fi["current"], target, fi["target"])
    yr = lambda m: today.year + (today.month - 1 + m) // 12 if m is not None else None  # noqa: E731
    return {"month": cur, "day": today.day, "days": end.day, "through": _one(conn, "SELECT MAX(date) FROM v_transactions"),
            "payday": payday.isoformat() if payday else None, "pay_due": pay_due,
            "lines": lines, "groups": groups, "profit": profit, "cash_now": cash_now, "cash_end": cash_end, "plan": plan,
            "target": target, "moved": moved, "invest": invest, "can_invest": can_invest,
            "score": [dict(zip(("name", "status", "value", "note"), s)) for s in score], "todo": todo,
            "headline": headline, "fi": fi, "avg_saved": saver["avg_12m"],
            "fi_year_pace": yr(pace_m), "fi_year_plan": yr(plan_m)}


# ---- goals -----------------------------------------------------------------------------------

def personal_annual_spend(conn) -> float:
    today = date.today()
    return round(_one(conn, """SELECT SUM(personal_spend) FROM v_monthly_cashflow WHERE month >= ? AND month < ?""",
                      _month(_add_months(today.replace(day=1), -12)), _month(today)), 2)


def investable(conn) -> dict:
    b = {r["type"]: r["v"] for r in conn.execute("""SELECT type, SUM(current) AS v FROM v_balances_latest
                                                    WHERE in_net_worth = 1 GROUP BY type""")}
    net_cash = (b.get("depository") or 0) - (b.get("credit") or 0)
    inv = b.get("investment") or 0
    return {"net_cash": round(net_cash, 2), "investments": round(inv, 2), "total": round(net_cash + inv, 2)}


def goals(conn) -> list[dict]:
    out, inv = [], investable(conn)
    spend = personal_annual_spend(conn)
    mult = float(setting(conn, "fi.multiple"))
    out.append({"name": "Financial independence", "current": inv["total"], "target": round(spend * mult, -3),
                "detail": f"{mult:.0f}× your personal spending ({spend:,.0f}/yr). Counts cash + vested investments, "
                          "not home equity."})
    bal, rate, as_of = (setting(conn, "autoloan.balance"), setting(conn, "autoloan.rate"), setting(conn, "autoloan.as_of"))
    pay = _one(conn, """SELECT last_amount FROM recurring_charges WHERE merchant LIKE '%auto loan%' LIMIT 1""")
    if bal and pay:
        r = float(rate or 0) / 100 / 12
        b, n = float(bal), 0
        d0 = date.fromisoformat(str(as_of)) if as_of else date.today()
        n_since = max(0, (date.today().year - d0.year) * 12 + date.today().month - d0.month)
        for _ in range(n_since):
            b = b * (1 + r) - pay
        rem = max(0.0, b)
        while b > 0 and n < 600:
            b = b * (1 + r) - pay
            n += 1
        out.append({"name": "Auto loan paid off", "current": float(bal) - rem, "target": float(bal),
                    "detail": f"About {rem:,.0f} left; done around {_month(_add_months(date.today(), n))} at {pay:,.0f}/mo."})
    return out


# ---- investments ----------------------------------------------------------------------------

def _class(ticker: str | None, sec_type: str | None, is_cash: int, employer: str = "") -> str:
    t = (ticker or "").upper()
    if employer and t == employer:
        return "employer"
    for k, tickers in ASSET_CLASS.items():
        if t in tickers:
            return k
    if is_cash or sec_type == "cash" or t.startswith("CUR:"):
        return "bonds_cash"
    if sec_type in ("fixed income",):
        return "bonds_cash"
    if sec_type == "equity":
        return "other_stocks"
    return "us_stocks" if sec_type in ("etf", "mutual fund") else "other_stocks"


def allocation(conn) -> dict:
    vals: dict[str, float] = {}
    itemized = {r["account_name"] for r in _rows(conn, "SELECT DISTINCT account_name FROM v_holdings_latest")}
    for h in _rows(conn, """SELECT h.ticker, h.security_type, h.is_cash_equivalent, h.value, h.account_name
                            FROM v_holdings_latest h
                            JOIN accounts a ON a.name = h.account_name AND a.in_net_worth = 1"""):
        k = _class(h["ticker"], h["security_type"], h["is_cash_equivalent"], str(setting(conn, "employer.ticker") or "").upper())
        vals[k] = vals.get(k, 0) + (h["value"] or 0)
    not_itemized = [r for r in _rows(conn, """SELECT institution, name, current FROM v_balances_latest
                                              WHERE type = 'investment' AND in_net_worth = 1 AND current >= 1""")
                    if r["name"] not in itemized]
    if not_itemized:
        vals["not_itemized"] = sum(r["current"] for r in not_itemized)
    total = sum(vals.values()) or 1
    itemized_total = sum(v for k, v in vals.items() if k != "not_itemized") or 1
    order = ["us_stocks", "international", "employer", "speculative", "other_stocks", "bonds_cash", "not_itemized"]
    rows = []
    for k in order:
        if k not in vals and not (k in ("international", "bonds_cash") and setting(conn, f"target.{k}")):
            continue
        tgt = setting(conn, f"target.{k}") if k in ("us_stocks", "international", "employer", "speculative", "bonds_cash") else None
        v = vals.get(k, 0)
        rows.append({"key": k, "label": CLASS_LABEL[k], "value": round(v, 2),
                     "pct": None if k == "not_itemized" else round(v / itemized_total, 4),
                     "target": float(tgt) if tgt is not None else None, "cap": k in ("employer", "speculative")})
    unvested = _rows(conn, """SELECT institution, name, current FROM v_balances_latest
                              WHERE in_net_worth = 0 AND current > 0""")
    return {"rows": rows, "total": round(total, 2), "itemized": round(itemized_total, 2), "unvested": unvested,
            "not_itemized": [f"{r['institution']} {r['name']}" for r in not_itemized]}


def growth(conn) -> dict:
    nw = _rows(conn, "SELECT date, investments FROM v_net_worth_daily WHERE is_complete = 1 ORDER BY date")
    out = {"since": None}
    if len(nw) >= 2:
        first, last = nw[0], nw[-1]
        put_in = _one(conn, """SELECT -SUM(amount) FROM v_transactions WHERE category = 'Investment Transfer'
                               AND account_type = 'depository' AND date > ?""", first["date"])
        change = last["investments"] - first["investments"]
        out = {"since": first["date"], "start": first["investments"], "end": last["investments"],
               "contributions": round(put_in, 2), "market": round(change - put_in, 2)}
    cb = conn.execute("""SELECT SUM(cost_basis), SUM(value) FROM v_holdings_latest
                         WHERE cost_basis IS NOT NULL AND is_cash_equivalent = 0""").fetchone()
    out["cost_basis"], out["basis_value"] = (round(cb[0] or 0, 2), round(cb[1] or 0, 2))
    return out


# ---- taxes -----------------------------------------------------------------------------------

def taxes(conn) -> dict:
    yr = date.today().year
    lim = LIMITS.get(yr) or LIMITS[max(LIMITS)]
    hsa = _one(conn, """SELECT -SUM(it.amount) FROM investment_transactions it JOIN accounts a ON a.id = it.account_id
                        WHERE a.subtype = 'hsa' AND it.subtype IN ('deposit', 'contribution') AND it.date >= ?""",
               f"{yr}-01-01")
    k401, ira = setting(conn, "contrib.401k_ytd"), setting(conn, "contrib.ira_ytd")
    # IRA contributions and Roth conversions this year, from brokerage data (prior-year contributions excluded)
    seen = _one(conn, """SELECT -SUM(it.amount) FROM investment_transactions it JOIN accounts a ON a.id = it.account_id
                         WHERE a.subtype IN ('ira', 'roth') AND UPPER(it.name) LIKE '%CONTRIB%'
                           AND UPPER(it.name) NOT LIKE '%PRIOR%' AND it.date >= ?""", f"{yr}-01-01")
    conv = _one(conn, """SELECT -SUM(it.amount) FROM investment_transactions it JOIN accounts a ON a.id = it.account_id
                         WHERE a.subtype = 'roth' AND UPPER(it.name) LIKE '%ROTH CONV%' AND it.date >= ?""", f"{yr}-01-01")
    if ira is None and seen:
        ira = seen
    room = [{"name": "401(k) (your contributions)", "done": float(k401) if k401 is not None else None, "limit": lim["401k"],
             "how": "Not visible in bank data: tell Claude the year-to-date number from your pay stub."},
            {"name": "Roth / backdoor IRA", "done": float(ira) if ira is not None else None, "limit": lim["ira"],
             "how": (f"Seen in brokerage data; {conv:,.0f} converted to Roth (backdoor done)." if conv
                     else "Seen in brokerage data." if seen else "Tell Claude how much you contributed this year.")},
            {"name": "HSA", "done": round(hsa, 2), "limit": lim["hsa_self"],
             "how": f"Self-only limit shown; family coverage allows {lim['hsa_family']:,}."}]
    losses = _rows(conn, """SELECT ticker, security_name, account_name, value, unrealized_gain FROM v_holdings_latest
                            WHERE is_taxable = 1 AND unrealized_gain < -50 ORDER BY unrealized_gain""")
    refunds = _rows(conn, """SELECT substr(date, 1, 4) AS year, ROUND(SUM(income), 2) AS amount FROM v_transactions
                             WHERE category = 'Tax Refund' GROUP BY 1 ORDER BY 1""")
    sales = _one(conn, """SELECT -SUM(it.amount) FROM investment_transactions it JOIN accounts a ON a.id = it.account_id
                          WHERE it.type = 'sell' AND a.is_taxable = 1 AND it.date >= ?""", f"{yr}-01-01")
    # taxable dividends and capital-gain distributions (reinvested, so not in cash income) -> 1099-DIV
    divs = _one(conn, """SELECT -SUM(it.amount) FROM investment_transactions it JOIN accounts a ON a.id = it.account_id
                         WHERE a.is_taxable = 1 AND it.type = 'cash'
                           AND (it.subtype IN ('dividend', 'interest', 'qualified dividend', 'non-qualified dividend')
                                OR it.subtype LIKE '%capital gain%') AND it.date >= ?""", f"{yr}-01-01")
    return {"year": yr, "room": room, "losses": losses, "dividends": round(divs, 2), "loss_total": round(sum(l["unrealized_gain"] for l in losses), 2),
            "refunds": refunds, "taxable_sales": round(sales, 2)}


# ---- rental ----------------------------------------------------------------------------------

def _m0(v) -> str:
    return f"${v:,.0f}"


def depreciation(conn, in_service: str) -> dict | None:
    """Straight-line building depreciation, mid-month convention. Land isn't depreciable; improvements are.
    An estimate for planning: a CPA (and possibly a cost segregation study) sets the real numbers."""
    price = setting(conn, "home.purchase_price")
    if not price:
        return None
    closing = float(setting(conn, "home.closing_costs") or 0)
    improvements = float(setting(conn, "home.improvements") or 0)
    land = float(setting(conn, "home.land_share") or 0)
    years = float(setting(conn, "rental.depreciation_years") or 39)
    basis = round((float(price) + closing) * (1 - land) + improvements, 2)
    annual = basis / years
    y0, m0 = map(int, str(in_service)[:7].split("-"))
    first = annual * (12 - m0 + 0.5) / 12
    by_year = {str(y): round(first if y == y0 else annual, 2) for y in range(y0, date.today().year + 2)}
    return {"basis": basis, "years": years, "annual": round(annual, 2), "monthly": round(annual / 12, 2),
            "in_service": str(in_service)[:7], "land_share": land, "price": float(price), "closing": closing,
            "improvements": improvements, "by_year": by_year,
            # cost segregation typically moves ~20-30% of the building basis to 5/7/15-year property,
            # which may qualify for bonus depreciation in year one
            "costseg_low": round(basis * 0.20, -3), "costseg_high": round(basis * 0.30, -3)}


def _split_mortgage(m: dict, p) -> None:
    """Split a month's mortgage payment into interest, principal and escrow (the rest) using the schedule."""
    has_pay = m["mortgage"] > 0
    m["interest"] = round(p.interest, 2) if p and has_pay else 0.0
    m["principal"] = round(p.principal, 2) if p and has_pay else 0.0
    m["escrow"] = round(m["mortgage"] - m["interest"] - m["principal"], 2) if p and has_pay else 0.0


def _schedule_e_line(category: str | None, merchant: str | None) -> str:
    return next(n for n, pat in SCHEDULE_E
                if re.search(pat, category or "", re.I) or (pat != r".*" and re.search(pat, merchant or "", re.I)))


def rental(conn) -> dict:
    today = date.today()
    start = _month(_add_months(today.replace(day=1), -12))
    op_start = setting(conn, "rental.start_month")
    if op_start and str(op_start) > start:                 # leave out setup months
        start = str(op_start)
    terms = home.loan_terms(conn)
    sched = {p.month: p for p in home.schedule(terms)} if terms else {}
    ledger = _rows(conn, "SELECT * FROM v_rental_ledger WHERE month >= ? ORDER BY date", start)
    months: dict[str, dict] = {}
    for r in ledger:
        m = months.setdefault(r["month"], {"month": r["month"], "Airbnb": 0.0, "VRBO": 0.0, "Other": 0.0,
                                           "operating": 0.0, "mortgage": 0.0})
        if r["line"] == "revenue":
            src = next((n for n, pat in PLATFORMS if re.search(pat, f"{r['merchant']} {r['description']}", re.I)), "Other")
            m[src] += r["amount"]
        elif r["line"] == "mortgage":
            m["mortgage"] += -r["amount"]
        else:
            m["operating"] += -r["amount"]
    rows = []
    for k in sorted(months):
        m = months[k]
        _split_mortgage(m, sched.get(k))
        m["revenue"] = round(m["Airbnb"] + m["VRBO"] + m["Other"], 2)
        m["cash_flow"] = round(m["revenue"] - m["operating"] - m["mortgage"], 2)
        rows.append({k2: (round(v, 2) if isinstance(v, float) else v) for k2, v in m.items()})
    full = [r for r in rows if r["month"] < _month(today)]
    tot = {k: round(sum(r[k] for r in full), 2) for k in
           ("revenue", "Airbnb", "VRBO", "operating", "mortgage", "interest", "principal", "escrow", "cash_flow")}
    recent = full[-6:]
    pay = statistics.mean([r["mortgage"] for r in full[-3:] if r["mortgage"]] or [0])
    breakeven = round(pay + (statistics.mean([r["operating"] for r in recent]) if recent else 0), 2)
    # Winter (Dec-Mar): the current one while it's on, otherwise the last one; setup months don't count
    in_winter = today.month == 12 or today.month <= 3
    w_end = today.year + 1 if today.month == 12 else today.year    # the year the winter ends in
    w_from, w_to = f"{w_end - 1}-12", f"{w_end}-04"
    winter = [r for r in _rows(conn, "SELECT * FROM v_rental_monthly WHERE month >= ? AND month < ? AND month >= ?",
                               w_from, w_to, start)]
    # Schedule E: this calendar year, from the month the rental was in service
    yr = str(today.year)
    e_from = max(f"{yr}-01", str(op_start)[:7]) if op_start else f"{yr}-01"
    sched_e: dict[str, dict] = {}
    for r in _rows(conn, """SELECT category, merchant, -amount AS cost FROM v_rental_ledger
                            WHERE line = 'operating' AND date >= ?""", f"{e_from}-01"):
        line = _schedule_e_line(r["category"], r["merchant"])
        e = sched_e.setdefault(line, {"line": line, "amount": 0.0, "merchants": {}})
        e["amount"] += r["cost"]
        e["merchants"][r["merchant"]] = e["merchants"].get(r["merchant"], 0) + r["cost"]
    ytd_months = [m for m in home.schedule(terms, through=_month(today)) if m.month >= e_from and m.month.startswith(yr)] if terms else []
    paid_months = {r["month"] for r in _rows(conn, "SELECT month FROM v_rental_monthly WHERE mortgage > 0 AND month >= ?", e_from)}
    interest_ytd = round(sum(p.interest for p in ytd_months if p.month in paid_months), 2)
    escrow_ytd = round(_one(conn, "SELECT SUM(mortgage) FROM v_rental_monthly WHERE month >= ?", e_from)
                       - sum(p.interest + p.principal for p in ytd_months if p.month in paid_months), 2)
    dep = depreciation(conn, setting(conn, "rental.start_month") or start)
    sched_rows = [{"line": "Mortgage interest (estimated)", "amount": interest_ytd, "top": "from the amortization schedule"},
                  {"line": "Property tax & insurance (escrow, estimated)", "amount": escrow_ytd,
                   "top": "mortgage payment minus principal and interest"}]
    if dep and dep["by_year"].get(yr):
        sched_rows.append({"line": "Depreciation (estimated)", "amount": dep["by_year"][yr],
                           "top": f"{_m0(dep['basis'])} building basis over {dep['years']:g} years"})
    for e in sorted(sched_e.values(), key=lambda e: -e["amount"]):
        top = sorted(e["merchants"].items(), key=lambda kv: -kv[1])[:3]
        sched_rows.append({"line": e["line"], "amount": round(e["amount"], 2),
                           "top": ", ".join(f"{k} {v:,.0f}" for k, v in top)})
    # Property
    values = home.home_values(conn)
    hist = []
    if values and terms:
        for m, v in values:
            hist.append({"month": m, "value": v, "loan": home.balance_on(terms, m)})
    prop = None
    if values:
        loan = home.balance_on(terms, _month(today)) if terms else None
        prop = {"value": values[-1][1], "as_of": values[-1][0], "loan": loan,
                "equity": round(values[-1][1] - (loan or 0), 2),
                "ltv": round(loan / values[-1][1], 3) if loan else None,
                "purchase": setting(conn, "home.purchase_price"), "anchor": setting(conn, "home.anchor_value"),
                "anchor_month": setting(conn, "home.anchor_month"),
                "rate": terms["rate"] if terms else None, "pi": terms["payment"] if terms else None,
                "history": hist}
    n = len(full)
    avg = {k: round(v / n, 2) for k, v in tot.items()} if n else {}
    return {"months": rows, "ttm": tot, "avg": avg, "n_months": n, "since": full[0]["month"] if full else start,
            "setup_excluded": bool(op_start), "breakeven": breakeven, "winter": winter,
            "winter_live": in_winter, "winter_label": f"{w_from}..{w_to}",
            "depreciation": dep, "schedule_e_from": e_from, "schedule_e": sched_rows, "schedule_e_total": round(sum(r["amount"] for r in sched_rows), 2),
            "property": prop, "year": yr}


def _decisions(conn, base, full, ttm, life, st, terms, dep, cur, op_start) -> dict:
    """Inputs for the decision tools: break-even in nights and price, what-if baseline, money invested and
    returns, the keep-or-change comparison, the plan and tax facts. Only facts and settings: the page's
    sliders do the arithmetic so the owner can move them."""
    today = date.today()
    per_month = 365.25 / 12
    op = [r for r in full if not op_start or r["month"] >= str(op_start)]
    basis = op[-12:] or full[-12:]                     # current setup: months since full operation (up to 12)
    n = len(basis) or 1
    sp = (st["periods"].get("op") or st["periods"]["ttm"]) if st else None
    adr = sp["adr"] if sp else None
    occ = sp["occupancy"] if sp else None
    be = base["breakeven"]
    breakeven = {"monthly": be, "adr": adr, "occupancy": occ, "months": n, "from": basis[0]["month"] if basis else None,
                 "nights": round(be / adr, 1) if adr else None,
                 "occ_needed": round(be / adr / per_month, 3) if adr else None,
                 "adr_needed": round(be / (occ * per_month), 2) if occ else None,
                 "has_winter": any(r["month"][5:] in ("12", "01", "02", "03") for r in basis)}
    bal = home.balance_on(terms, cur) if terms else None
    made = len(home.schedule(terms, through=cur)) if terms else 0
    whatif = {"adr": adr, "occupancy": occ, "operating": round(sum(r["operating"] for r in basis) / n, 2),
              "escrow": round(sum(r["escrow"] for r in basis) / n, 2), "balance": bal,
              "rate": terms["rate"] if terms else None, "months_left": (terms["term_months"] - made) if terms else None,
              "pi": terms["payment"] if terms else None, "depreciation": dep["annual"] if dep else 0}
    # money the owners have put in: purchase + closing + remodel - the mortgage, plus costs before the first
    # payout, plus every month the business didn't cover itself (net of the months it paid out)
    price, closing, improve = (float(setting(conn, k) or 0) for k in ("home.purchase_price", "home.closing_costs", "home.improvements"))
    principal0 = float(terms["principal"]) if terms else 0
    equity_in = round(price + closing + improve - principal0, 2) if price else None
    prop = base["property"]
    invest = None
    if equity_in is not None:
        cash_in = round(equity_in - life["cash_flow"], 2)
        invest = {"price": price, "closing": closing, "improvements": improve, "loan": principal0, "equity_in": equity_in,
                  "cum_cash_flow": life["cash_flow"], "cash_in": cash_in,
                  "equity_now": prop["equity"] if prop else None, "value": prop["value"] if prop else None,
                  "cash_on_cash": round(ttm["cash_flow"] / cash_in, 4) if cash_in else None,
                  "return_ex_appreciation": round((ttm["cash_flow"] + ttm["principal"]) / cash_in, 4) if cash_in else None,
                  "losing_months_12": round(-sum(r["cash_flow"] for r in full[-12:] if r["cash_flow"] < 0), 2),
                  "owner_share": setting(conn, "rental.owner_share")}
    alt = {"ltr_rent": setting(conn, "rental.ltr_rent"), "mtr_rent": setting(conn, "rental.mtr_rent"),
           "sell_cost_pct": float(setting(conn, "home.sell_cost_pct") or 0.07),
           "value": prop["value"] if prop else None, "loan": bal,
           "str_revenue": ttm["revenue"], "str_operating": ttm["operating"], "mortgage": ttm["mortgage"],
           "principal": ttm["principal"], "months": ttm["months"]}
    py = setting(conn, "rental.plan_year")
    plan = {"year": str(py) if py else None, "revenue": setting(conn, "rental.plan_revenue"),
            "nights": setting(conn, "rental.plan_nights"), "operating": setting(conn, "rental.plan_operating")}
    tax = {"marginal": setting(conn, "tax.marginal_rate"), "hours": setting(conn, "rental.hours"),
           "use": st["use"] if st else {}}
    return {"breakeven_detail": breakeven, "whatif": whatif, "invest": invest, "alt": alt, "plan": plan, "tax": tax}


_BIZ_SUMS = ("revenue", "Airbnb", "VRBO", "Other", "payouts", "refunds", "operating", "noi", "mortgage",
             "interest", "principal", "escrow", "cash_flow", "depreciation", "taxable")


def rental_business(conn, base: dict | None = None) -> dict:
    """The rental as a stand-alone business, for the rental review page: every month since the first
    payout, a P&L by Schedule E line, yearly totals, unit economics and things to check at a review.
    Builds on `rental()` (pass it as `base` to avoid recomputing) for break-even, Schedule E and property."""
    base = base or rental(conn)
    today = date.today()
    cur = _month(today)
    terms = home.loan_terms(conn)
    sched = {p.month: p for p in home.schedule(terms)} if terms else {}
    op_start = setting(conn, "rental.start_month")
    dep = base["depreciation"]
    ledger = _rows(conn, "SELECT * FROM v_rental_ledger ORDER BY date")
    first_rev = next((r["month"] for r in ledger if r["line"] == "revenue" and r["amount"] > 0), None)
    if not first_rev:
        return {"months": [], "since": None, "month": cur}
    preopen = [r for r in ledger if r["month"] < first_rev]
    lines = [n for n, _ in SCHEDULE_E]
    months: dict[str, dict] = {}
    m = first_rev
    while m <= cur:                                      # every month, including ones with no activity
        months[m] = {"month": m, **{k: 0.0 for k in _BIZ_SUMS}, "opex": {ln: 0.0 for ln in lines}}
        y, mo = map(int, m.split("-"))
        m = f"{y + mo // 12}-{mo % 12 + 1:02d}"
    merchants: dict[tuple, dict] = {}
    yr_ago = _month(_add_months(today.replace(day=1), -12))
    for r in ledger:
        if r["month"] < first_rev:
            continue
        mm = months[r["month"]]
        if r["line"] == "revenue":
            src = next((n for n, pat in PLATFORMS if re.search(pat, f"{r['merchant']} {r['description']}", re.I)), "Other")
            mm[src] += r["amount"]
            mm["payouts" if r["amount"] > 0 else "refunds"] += 1
        elif r["line"] == "mortgage":
            mm["mortgage"] += -r["amount"]
        else:
            ln = _schedule_e_line(r["category"], r["merchant"])
            mm["opex"][ln] += -r["amount"]
            mm["operating"] += -r["amount"]
            if yr_ago <= r["month"] < cur:
                e = merchants.setdefault((r["merchant"] or r["description"], ln), {"merchant": r["merchant"] or r["description"],
                                                                                   "line": ln, "amount": 0.0, "n": 0})
                e["amount"] += -r["amount"]
                e["n"] += 1
    rows = []
    for k in sorted(months):
        mm = months[k]
        _split_mortgage(mm, sched.get(k))
        mm["revenue"] = mm["Airbnb"] + mm["VRBO"] + mm["Other"]
        mm["noi"] = mm["revenue"] - mm["operating"]
        mm["cash_flow"] = mm["noi"] - mm["mortgage"]
        mm["depreciation"] = dep["monthly"] if dep and k >= dep["in_service"] else 0.0
        mm["taxable"] = mm["noi"] - mm["interest"] - mm["escrow"] - mm["depreciation"]
        mm["partial"] = k == cur
        mm["phase"] = "early" if op_start and k < str(op_start) else "normal"
        mm["opex"] = {ln: round(v, 2) for ln, v in mm["opex"].items()}
        rows.append({k2: (round(v, 2) if isinstance(v, float) else v) for k2, v in mm.items()})

    def total(rs: list[dict]) -> dict:
        t = {k: round(sum(r[k] for r in rs), 2) for k in _BIZ_SUMS}
        t["opex"] = {ln: round(sum(r["opex"][ln] for r in rs), 2) for ln in lines}
        t["months"] = len(rs)
        t["profitable"] = sum(1 for r in rs if r["cash_flow"] > 0)
        t["margin"] = round(t["noi"] / t["revenue"], 3) if t["revenue"] else None
        t["expense_ratio"] = round(t["operating"] / t["revenue"], 3) if t["revenue"] else None
        t["avg_payout"] = round(t["revenue"] / t["payouts"], 2) if t["payouts"] else None
        t["coverage"] = round(t["revenue"] / t["mortgage"], 3) if t["mortgage"] else None
        return t

    full = [r for r in rows if not r["partial"]]
    years = {y: total([r for r in rows if r["month"].startswith(y)]) for y in sorted({r["month"][:4] for r in rows})}
    ttm = total(full[-12:])
    life = total(rows)
    # same months last year, for a fair year-over-year comparison of the year so far
    yr, ly = str(today.year), str(today.year - 1)
    ytd_full = [r for r in full if r["month"].startswith(yr)]
    same_ly = [r for r in rows if r["month"].startswith(ly) and r["month"][5:] in {x["month"][5:] for x in ytd_full}]
    yoy = {"months": [r["month"][5:] for r in ytd_full], "this": total(ytd_full), "last": total(same_ly) if same_ly else None}
    # things to check at a review
    review = []
    last_pay = next((r["date"] for r in reversed(ledger) if r["line"] == "revenue" and r["amount"] > 0), None)
    if last_pay:
        gap = (today - date.fromisoformat(last_pay)).days
        review.append({"level": "warn" if gap > 21 else "good", "title": f"Last payout {gap} days ago ({last_pay})",
                       "detail": "Over three weeks without a payout: check the calendar, pricing and listing status." if gap > 21
                       else "Payouts are arriving."})
    last = full[-1] if full else None
    if last:
        if terms and last["mortgage"] == 0:
            review.append({"level": "alert", "title": f"No mortgage payment recorded in {last['month']}",
                           "detail": "Paid from an account that isn't linked, or not tagged as rental? Check the books."})
        avg = {ln: (sum(r["opex"][ln] for r in full[-13:-1]) / max(1, len(full[-13:-1]))) for ln in lines}
        for ln in lines:
            if last["opex"][ln] > max(200, 2 * avg[ln]):
                review.append({"level": "warn", "title": f"{ln}: {_m0(last['opex'][ln])} in {last['month']}",
                               "detail": f"More than twice the usual {_m0(avg[ln])}/month. One-off purchase or a new recurring cost?"})
        status = "good" if last["cash_flow"] >= 0 else "warn"
        review.append({"level": status, "title": f"{last['month']} cash flow {'+' if last['cash_flow'] >= 0 else '-'}{_m0(abs(last['cash_flow']))}",
                       "detail": f"Revenue {_m0(last['revenue'])} against break-even of {_m0(base['breakeven'])}."})
    other = [r for r in ledger if r["line"] == "operating" and r["date"] >= (today - timedelta(days=90)).isoformat()
             and _schedule_e_line(r["category"], r["merchant"]).startswith("Other")]
    if other:
        review.append({"level": "info", "title": f"{len(other)} costs in the last 90 days filed under Other ({_m0(-sum(r['amount'] for r in other))})",
                       "detail": "Recategorize them so the tax lines are right, or confirm they're business costs."})
    review.append({"level": "info", "title": "Costs paid outside linked accounts aren't here",
                   "detail": "Cash, a co-owner's cards or a separate account: add them to the business books so the P&L is complete."})
    recent = [{k: r[k] for k in ("date", "merchant", "category", "line", "amount")}
              for r in reversed(ledger) if r["date"] >= (today - timedelta(days=45)).isoformat()]
    st = stays.metrics(conn, op_start, today)
    match = stays.match_payouts(conn, today) if st else {}
    if match and (match["extra"] or match["diff"]):
        review.insert(0, {"level": "warn", "title": "Bank payouts and the bookings don't fully agree",
                          "detail": f"{len(match['extra'])} payouts ({_m0(match['extra_total'])}) match no booking and "
                                    f"{len(match['diff'])} were paid a different amount ({_m0(match['diff_total'])}). See Data checks."})
    if st and st["overlaps"]:
        review.insert(0, {"level": "warn", "title": f"{len(st['overlaps'])} nights booked twice in the books",
                          "detail": "Two stays cover the same night: " + ", ".join(st["overlaps"][:4]) + ". Fix the dates in the Bookings tab."})
    if st:
        p30 = st["pace"][0]
        if p30["nights"] < 0.6 * base["breakeven"] / max(1, (st["periods"].get("op") or st["periods"]["ttm"])["adr"] or 1):
            review.append({"level": "warn", "title": f"{p30['nights']} nights booked in the next 30 days ({_m0(p30['revenue'])})",
                           "detail": "Well under what break-even needs. Consider a price drop or last-minute discount for open dates."})
    return {"stays": st, "match": match, **_decisions(conn, base, full, ttm, life, st, terms, dep, cur, op_start),
            "month": cur, "since": first_rev, "op_start": op_start, "lines": lines, "months": rows, "years": years,
            "ttm": ttm, "life": life, "yoy": yoy, "breakeven": base["breakeven"],
            "preopen": {"total": round(-sum(r["amount"] for r in preopen), 2), "n": len(preopen)},
            "merchants": sorted(({**v, "amount": round(v["amount"], 2)} for v in merchants.values()), key=lambda v: -v["amount"])[:15],
            "recent": recent, "review": review, "books_url": setting(conn, "rental.books_url"),
            "schedule_e": base["schedule_e"], "schedule_e_total": base["schedule_e_total"], "schedule_e_from": base["schedule_e_from"],
            "depreciation": dep, "property": base["property"], "winter": base["winter"], "winter_live": base["winter_live"],
            "year": base["year"]}


# ---- cards -----------------------------------------------------------------------------------

def cards(conn) -> dict:
    today = date.today()
    since = (today - timedelta(days=365)).isoformat()
    accts = _rows(conn, """SELECT id, name, official_name, mask FROM accounts
                           WHERE type = 'credit' AND is_active = 1 ORDER BY mask""")
    for a in accts:
        a["product"] = setting(conn, f"card.{a['mask']}")
        a["label"] = (CARD_PRODUCTS[a["product"]][0] if a["product"] in CARD_PRODUCTS
                      else (a["official_name"] or a["name"])) + f" ··{a['mask']}"
    spend = _rows(conn, """SELECT account_id, category, ROUND(SUM(spend), 2) AS spend FROM v_transactions
                           WHERE account_type = 'credit' AND scope = 'personal' AND date >= ? AND spend > 0
                           GROUP BY account_id, category""", since)
    known = {a["id"]: a["product"] for a in accts if a["product"] in CARD_PRODUCTS}
    rate = lambda prod, cat: CARD_PRODUCTS[prod][1].get(cat, CARD_PRODUCTS[prod][1]["_"])  # noqa: E731
    cats: dict[str, dict] = {}
    for s in spend:
        c = cats.setdefault(s["category"], {"category": s["category"], "total": 0.0, "by_card": {}, "earned": 0.0})
        c["total"] += s["spend"]
        c["by_card"][s["account_id"]] = s["spend"]
        if s["account_id"] in known:
            c["earned"] += s["spend"] * rate(known[s["account_id"]], s["category"]) / 100
    missed = 0.0
    for c in cats.values():
        personal = [p for p in set(known.values()) if not p.startswith("amex_blue_business")]
        if personal and all(aid in known for aid in c["by_card"]):
            best = max(personal, key=lambda p: rate(p, c["category"]))
            c["best"] = CARD_PRODUCTS[best][0]
            c["best_rate"] = rate(best, c["category"])
            c["missed"] = round(c["total"] * c["best_rate"] / 100 - c["earned"], 2)
            missed += max(0, c["missed"])
    rows = sorted(cats.values(), key=lambda c: -c["total"])
    return {"cards": accts, "rows": rows, "products_known": len(known), "missed_total": round(missed, 2),
            "product_keys": {k: v[0] for k, v in CARD_PRODUCTS.items()}}


# ---- year over year --------------------------------------------------------------------------

def year_over_year(conn) -> list[dict]:
    today = date.today()
    this_start, last_start = f"{today.year}-01-01", f"{today.year - 1}-01-01"
    last_end = today.replace(year=today.year - 1).isoformat()
    return _rows(conn, """SELECT category,
                                 ROUND(SUM(CASE WHEN date >= ? THEN spend ELSE 0 END), 2) AS this_ytd,
                                 ROUND(SUM(CASE WHEN date >= ? AND date <= ? THEN spend ELSE 0 END), 2) AS last_ytd
                          FROM v_transactions WHERE scope = 'personal'
                            AND category_group IN ('Essential', 'Lifestyle', 'Financial')
                          GROUP BY category""", this_start, last_start, last_end)


# ---- net worth breakdown ------------------------------------------------------------------

RETIREMENT = {"401k", "403b", "457b", "ira", "roth", "roth 401k", "sep ira", "simple ira", "keogh", "pension",
              "retirement", "hsa", "401a", "thrift savings plan"}


def net_worth_parts(conn) -> dict:
    """Net worth as a balance sheet: what you own (by how reachable it is) and what you owe."""
    rows = [dict(r) for r in conn.execute("""SELECT name, type, subtype, current, in_net_worth FROM v_balances_latest
                          WHERE ABS(current) >= 1""")]
    groups = {k: {"key": k, "label": lab, "value": 0.0, "accounts": []} for k, lab in [
        ("cash", "Cash"), ("taxable", "Investments you can sell"), ("retirement", "Retirement & HSA"),
        ("home", "Home (est.)"), ("mortgage", "Mortgage (est.)"), ("cards", "Card balances"),
        ("loans", "Other loans"), ("unvested", "Unvested RSUs")]}
    for r in rows:
        t, sub = r["type"], (r["subtype"] or "").lower()
        if not r["in_net_worth"]:
            k = "unvested"
        elif t == "depository":
            k = "cash"
        elif t == "investment":
            k = "retirement" if sub in RETIREMENT else "taxable"
        elif t == "credit":
            k = "cards"
        elif t == "loan":
            k = "mortgage" if sub == "mortgage" else "loans"
        else:
            k = "home"
        groups[k]["value"] += r["current"]
        groups[k]["accounts"].append([r["name"], round(r["current"], 2)])
    g = {k: round(v["value"], 2) for k, v in groups.items()}
    cash = g["cash"] - g["cards"]
    owe = g["mortgage"] + g["cards"] + g["loans"]
    own = g["cash"] + g["taxable"] + g["retirement"] + g["home"]
    return {"cash": round(cash, 2), "investments": round(g["taxable"] + g["retirement"], 2),
            "home_equity": round(g["home"] - g["mortgage"], 2), "home": g["home"], "loan": g["mortgage"],
            "net_worth": round(own - owe, 2), "own": round(own, 2), "owe": round(owe, 2),
            # reachable = cash after cards + sellable investments; other loans count against it
            "reachable": round(cash + g["taxable"] - g["loans"], 2), "retirement": g["retirement"],
            "assets": [groups[k] for k in ("cash", "taxable", "retirement", "home") if groups[k]["accounts"]],
            "debts": [groups[k] for k in ("mortgage", "loans", "cards") if groups[k]["accounts"]],
            "unvested": groups["unvested"]}
