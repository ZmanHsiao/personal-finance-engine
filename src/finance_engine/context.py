"""Portable financial context: data/context/ — a brief any AI can read cold, plus the raw data.

Regenerated on every sync from the same numbers as the dashboard (dashboard.collect), so it never
disagrees with it. Everything stays on this machine (data/ is gitignored); you choose where to share it.

  CONTEXT.md        the brief: situation, net worth, plan, trends, investments, rental, taxes, gaps
  notes.md          durable facts and decisions in plain words (you or any AI can add to it)
  SCHEMA.md         what each CSV holds
  csv/*.csv         transactions, monthly, weekly, balances, holdings, accounts, rental
  history/          one copy of CONTEXT.md per week (the latest sync of that week)
"""

from __future__ import annotations

import csv
import sqlite3
from datetime import date, datetime
from pathlib import Path

NOTES_TEMPLATE = """# Notes

Durable facts, decisions and preferences that numbers alone don't show. Plain sentences, newest last.
Add with `uv run fin note "..."`, the `add_note` tool, or by editing this file. Included in CONTEXT.md.

"""

CSVS = {
    "transactions": ("""SELECT date, institution, account_name AS account, account_type, merchant, description, category,
                               category_group, scope, amount, ROUND(spend, 2) AS spend, income, is_transfer, is_pending
                        FROM v_transactions ORDER BY date""",
                     "Every transaction. amount < 0 = money out. spend/income are what the analysis counts: transfers, "
                     "card payments and investment moves are 0; rent counts at your share when partner.rent_share is set. "
                     "scope: personal or rental."),
    "monthly_cashflow": ("SELECT * FROM v_monthly_cashflow",
                         "Per month: income, spend, net, savings_rate (all scopes), personal_income/personal_spend, rental_net."),
    "monthly_category": ("SELECT * FROM v_monthly_category",
                         "Personal spending per month and category (category_group: Essential, Lifestyle, Financial)."),
    "weekly": ("SELECT * FROM weekly_scores ORDER BY week_start",
               "Per week (Monday start): net worth and its parts (from Dec 2026), cash after cards, personal income and "
               "spend, rental net, money moved into investments."),
    "net_worth_daily": ("SELECT * FROM v_net_worth_daily",
                        "Daily balances by type. is_complete = 1 when every counted account has a balance that day "
                        "(investment balances only exist from the first sync)."),
    "accounts": ("""SELECT institution, name, type, subtype, mask, signed_balance AS balance, in_net_worth, source,
                           snapshot_date AS as_of FROM v_balances_latest""",
                 "Latest balance per account. Cards and loans are negative. in_net_worth = 0: shown but not counted "
                 "(unvested RSUs). source: provider (bank), backfill, or estimate (home value, mortgage)."),
    "holdings": ("SELECT * FROM v_holdings_latest",
                 "Latest positions for accounts that report them, with cost basis and unrealized gain."),
    "income_statement": (lambda conn: _statement_rows(conn),
                         "Household income statement (the household run as a business, cash basis), long format: one row "
                         "per month and line. Sections: Revenue, Expenses, Profit, Where the profit went, Net worth. The "
                         "current month is partial. Profit = revenue + expenses (expenses are negative)."),
    "rental_monthly": ("SELECT * FROM v_rental_monthly",
                       "Short-term rental per month: revenue, operating expenses, mortgage payment, cash flow."),
}


def _statement_rows(conn) -> tuple[list[str], list[tuple]]:
    from . import planning
    st = planning.money_flow(conn)["statement"]
    out, section = [], ""
    for r in st["rows"]:
        if r["kind"] == "head":
            section = r["line"]
            continue
        if r["kind"] == "sub":
            section = "Expenses: " + r["line"].split(" (")[0].lower()
            continue
        sec = "Profit" if r["kind"] in ("profit",) or r["line"].startswith("Profit margin") else section
        for m in st["months"]:
            if r["v"].get(m) is not None:
                out.append((m, sec, r["line"], r["v"][m], int(m == st["current"])))
    return ["month", "section", "line", "value", "partial_month"], out


def _m(v, compact: bool = False) -> str:
    if v is None:
        return "—"
    a = abs(v)
    if compact and a >= 1e6:
        s = f"${a / 1e6:.2f}M"
    elif compact and a >= 1e4:
        s = f"${a / 1e3:.0f}K"
    else:
        s = f"${a:,.0f}"
    return ("-" if v < 0 else "") + s


def _p(v) -> str:
    return "—" if v is None else f"{v * 100:.0f}%"


def _table(head: list[str], rows: list[list]) -> list[str]:
    out = ["| " + " | ".join(head) + " |", "|" + "|".join("---" for _ in head) + "|"]
    out += ["| " + " | ".join("" if c is None else str(c) for c in r) + " |" for r in rows]
    return out + [""]


def _ym(m: str) -> str:
    return datetime.strptime(m, "%Y-%m").strftime("%b %Y")


def build(conn: sqlite3.Connection, notes: str = "") -> str:
    from . import audit, planning
    from .dashboard import collect
    d = collect(conn)
    nw, S, sv, R = d["nw"], d["snapshot"], d["saver"], d["rental"]
    st = {k: planning.setting(conn, k) for k in planning.SETTINGS}
    first = conn.execute("SELECT MIN(date), MAX(date), COUNT(*) FROM v_transactions").fetchone()
    last_sync = conn.execute("SELECT MAX(finished_at) FROM sync_runs").fetchone()[0]
    full = [c for c in d["cashflow"] if c["month"] < d["month"]]
    L: list[str] = []
    add = L.append

    add(f"# Financial context — as of {d['generated']}")
    add("")
    add("A self-contained brief of one household's finances, regenerated from bank data on every sync. "
        "Use it to answer questions, analyze, and make recommendations. Numbers are as of the date above; "
        "monthly figures are full calendar months unless noted. Raw data is in `csv/` (see SCHEMA.md); "
        "facts and decisions from the owner are in the Notes section at the end and take precedence over inferences.")
    add("")
    add(f"Data: {first[2]:,} transactions from {first[0]} to {first[1]}; last bank sync {str(last_sync or '')[:16]}. "
        "Sources: " + (", ".join(r[0] for r in conn.execute(
            "SELECT DISTINCT institution_name FROM connections ORDER BY institution_name")) or "none linked yet")
        + " via Plaid; any home value and mortgage are estimates.")
    add("")

    # ---- reading guide
    add("## How to read these numbers")
    for line in [
        ("**Personal vs rental.** A rental is tracked as a separate business (`scope = rental`). "
         "Personal spending, budgets and savings exclude it.")
        if conn.execute("SELECT 1 FROM transactions WHERE scope = 'rental' LIMIT 1").fetchone() else None,
        "**Spend** excludes transfers between own accounts, card payments and money moved into investments. "
        "Refunds reduce spend.",
        ("**Partner split.** A partner pays back " + _p(st["partner.rent_share"]) + " of the rent"
         + (f" (since {_ym(str(st['partner.since']))})" if st.get("partner.since") else "")
         + ", so rent counts at the owner's share and partner settle-ups are left out of spending.")
        if st.get("partner.rent_share") else None,
        "**Saved** = money moved from bank accounts into investments or savings that month. 401(k), RSU vests and HSA "
        "payroll contributions happen before pay lands, so they are not in income or savings figures.",
        "**Net worth** = cash after card balances + vested investments + home equity (estimated). Unvested RSUs are "
        "listed but not counted.",
        "**Investment observations are educational, not personalized advice.** Flag tax consequences and suggest a "
        "professional for large moves.",
    ]:
        if line:
            add(f"- {line}")
    add("")

    # ---- snapshot
    add("## Net worth")
    add(f"**{_m(nw['net_worth'])}** = reachable now {_m(nw['reachable'])} (cash after cards + sellable investments) "
        f"+ retirement & HSA {_m(nw['retirement'])} (penalty-free from 59½) + home equity {_m(nw['home_equity'])} (estimated).")
    add("")
    rows = [[g["label"], _m(g["value"]), "; ".join(f"{n} {_m(v)}" for n, v in g["accounts"])] for g in nw["assets"]]
    rows += [[g["label"], _m(-g["value"]), "; ".join(f"{n} {_m(-abs(v))}" for n, v in g["accounts"])] for g in nw["debts"]]
    if nw["unvested"]["accounts"]:
        rows.append(["Unvested RSUs (not counted)", _m(nw["unvested"]["value"]),
                     "; ".join(f"{n} {_m(v)}" for n, v in nw["unvested"]["accounts"])])
    L += _table(["Group", "Amount", "Accounts"], rows)
    wk = [w for w in d["weeks"] if w["net_worth"] is not None]
    if len(wk) >= 2:
        add(f"Change over the last {len(wk) - 1} week(s): {_m(wk[-1]['net_worth'] - wk[0]['net_worth'])}.")
        add("")

    # ---- plan
    add("## Plan and goals")
    add(f"- **Savings target:** {_m(sv['target'])}/month moved into the brokerage (after-tax pay). "
        f"Hit in {sv['hit_12m']} of the last 12 months; 12-month average {_m(sv['avg_12m'])}/month; "
        f"{date.today().year} so far {_m(sv['ytd'])} vs {_m(sv['ytd_target'])} target to date.")
    for g in d["goals"]:
        add(f"- **{g['name']}:** {_m(g['current'])} of {_m(g['target'])} ({_p(g['current'] / g['target'] if g['target'] else None)}). {g['detail']}")
    F, FR, P = d["flow"], d["flow"]["recent"], d["month_check"]["plan"]
    add(f"- **Budgets vs the saving target:** a typical month (12-mo avg profit without tax refunds {_m(P['profit'])}) with budgeted categories "
        f"at their budgets ({_m(P['monthly'])} monthly + {_m(P['yearly'])} yearly ÷ 12, vs {_m(P['budgeted_actual'])}/mo actually spent) "
        f"saves {_m(P['saves'])} vs the {_m(P['target'])} target ({'short' if P['spare'] < 0 else 'spare'} {_m(abs(P['spare']))}). "
        f"Yearly budgets could total up to {_m(P['yearly_room'])} and still hit it.")
    add(f"- **Household as a business, last 3 months (per month):** revenue {_m(FR['revenue'])} ("
        + "; ".join(f"{r['line']} {_m(r['monthly'])}" for r in FR["revenue_lines"]) + f"); expenses {_m(FR['expenses'])} = fixed {_m(FR['fixed'])} ("
        + "; ".join(f"{r['line']} {_m(r['monthly'])}" for r in FR["fixed_lines"]) + f") + variable {_m(FR['variable'])} ("
        + "; ".join(f"{r['line']} {_m(r['monthly'])}" for r in FR["variable_lines"]) + f"); profit {_m(FR['profit'])}.")
    for c in F["checks"]:
        add(f"- {c}")
    add("")
    add("Profit by month and where it went (household as a business, cash basis; line items per month in "
        "csv/income_statement.csv):")
    add("")
    L += _table(["Month", "Revenue", "Expenses", "Profit", "→ Brokerage", "→ Home equity", "→ Other out", "→ Cash after cards", "Put to work"],
                [[_ym(x["month"]), _m(x["revenue"]), _m(x["expenses"]), _m(x["profit"]), _m(x["brokerage"]), _m(x["equity"]),
                  _m(x["other_out"]), _m(x["cash"]), _p(x["put_to_work"])] for x in F["monthly"]])
    mc = d["month_check"]
    add(f"- **This month so far (day {mc['day']} of {mc['days']}, bank data through {mc['through']}):** {mc['headline']} "
        f"Cash after cards {_m(mc['cash_now'])} now, {_m(mc['cash_end'])} forecast at month end. To do:")
    for t in mc["todo"]:
        add(f"  - {t['title']}. {t['detail']}")
    add("")
    if d["budgets"]:
        last6 = sorted({x["month"] for x in d["monthly_categories"] if x["month"] < d["month"]})[-6:]
        avg6 = {}
        for r in d["monthly_categories"]:
            if r["month"] in last6:
                avg6[r["category"]] = avg6.get(r["category"], 0) + r["spend"] / len(last6)
        add(f"Monthly budgets ({_ym(d['month'])} so far):")
        add("")
        L += _table(["Category", "Budget", "Spent this month", "6-mo avg", "Status"],
                    [[b["category"], _m(b["monthly_limit"]), _m(b["spent"]), _m(avg6.get(b["category"])),
                      b["status"].replace("_", " ")] for b in d["budgets"]])
        add("Misc = personal lifestyle spending in categories with no budget of their own.")
    if d["budgets_yearly"]:
        add("")
        add(f"Yearly budgets (rare, bigger spending; {d['month'][:4]} so far):")
        add("")
        L += _table(["Category", "Year budget", "Spent this year", "This month", "Status"],
                    [[b["category"], _m(b["yearly_limit"]), _m(b["spent"]), _m(b["spent_this_month"]), b["status"]]
                     for b in d["budgets_yearly"]])

    # ---- cash flow
    add("## Personal cash flow by month")
    L += _table(["Month", "Income", "Spending", "Net", "Savings rate", "Moved to investments"],
                [[_ym(c["month"]), _m(c["income"]), _m(c["spend"]), _m(c["net"]), _p(c["savings_rate"]),
                  _m(next((m["saved"] for m in sv["months"] if m["month"] == c["month"]), None))] for c in full])
    if full:
        n = len(full)
        add(f"Averages over {n} months: income {_m(sum(c['income'] for c in full) / n)}, "
            f"spending {_m(sum(c['spend'] for c in full) / n)}. Income spikes are usually tax refunds.")
        add("")
    inc = d["income_sources"]
    if inc:
        add("Income sources, last 12 months: " + ", ".join(f"{r['category']} {_m(r['total'])}" for r in inc if r["total"] >= 1) + ".")
        add("")

    # ---- categories
    months = sorted({r["month"] for r in d["monthly_categories"] if r["month"] < d["month"]})[-12:]
    cats: dict[str, dict] = {}
    for r in d["monthly_categories"]:
        if r["month"] in months:
            cats.setdefault(r["category"], {})[r["month"]] = r["spend"]
    if cats:
        add("## Personal spending by category")
        rows = []
        for c, by in cats.items():
            a12 = sum(by.values()) / len(months)
            a3 = sum(by.get(m, 0) for m in months[-3:]) / 3
            rows.append((a12, [c, _m(a12), _m(a3), _m(by.get(months[-1], 0))]))
        L += _table(["Category", f"12-mo avg/mo", "Last 3 mo avg", _ym(months[-1])],
                    [r for a12, r in sorted(rows, key=lambda x: -x[0]) if abs(a12) >= 1])

    # ---- weekly
    if d["weeks"]:
        add("## Last 8 weeks (personal)")
        L += _table(["Week of", "Net worth", "Cash after cards", "Income", "Spent", "Invested"],
                    [[w["week_start"], _m(w["net_worth"]), _m(w["net_cash"]), _m(w["income"]), _m(w["spend"]),
                      _m(w["invested"])] for w in d["weeks"]])

    # ---- bills
    if d["bills"]:
        add("## Recurring bills")
        L += _table(["Bill", "Amount", "Per year", "Book", "Next", "Recent change"],
                    [[b["merchant"], _m(b["last_amount"]), _m(b["annualized_cost"]), b.get("book") or "personal",
                      b.get("next_expected"), (f"+{_m(b['price_change'])} since {b['price_changed_on']}"
                                               if b.get("price_change") else "")] for b in d["bills"]])

    # ---- investments
    A = d["allocation"]
    add("## Investments")
    add(f"Vested investments {_m(A['total'])}; positions are itemized for {_m(A['itemized'])} "
        "(accounts that report holdings). Targets are the owner's settings (`target.*`); caps are maximums.")
    add("")
    L += _table(["Class", "Value", "Share of itemized", "Target"],
                [[r["label"], _m(r["value"]), _p(r["pct"]), ("max " if r.get("cap") else "") + _p(r.get("target")) if r.get("target") is not None else ""]
                 for r in A["rows"]])
    if A["not_itemized"]:
        add("Not itemized (no positions reported): " + "; ".join(A["not_itemized"]) + ".")
        add("")
    if d["holdings"]:
        L += _table(["Ticker", "Name", "Value", "Cost basis", "Unrealized gain"],
                    [[h["ticker"], h["security_name"], _m(h["value"]), _m(h["cost"]), _m(h["gain"])] for h in d["holdings"]])
    g = d["growth"]
    if g and g.get("since"):
        add(f"Since {g['since']}: contributions {_m(g['contributions'])}, market change {_m(g['market'])}.")
        add("")

    # ---- rental
    B, PB, IB = d.get("bench"), d.get("prop_bench"), d.get("inv_bench")
    if IB:
        add(f"Brokerage & IRAs vs an S&P 500 shadow account (same balance on {IB['since']}, same deposits since): "
            f"{_m(IB['actual'])} vs {_m(IB['sp500'])} ({_m(IB['ahead'])}). Tracking builds up from {IB['since']}.")
    if B:
        add(f"vs the S&P 500 (FRED index; price return over the same dates, from the earliest price recorded in the "
            f"owner's transactions): {_p(B['sp500_share'])} of investments ({_m(B['sp500_value'])}) are S&P 500 index funds. "
            f"The other {_m(B['compared_value'])} is {_m(abs(B['ahead']))} {'ahead of' if B['ahead'] >= 0 else 'behind'} "
            "the same money in the S&P 500:")
        add("")
        L += _table(["Fund", "Value", "Since", "Fund return", "S&P 500", "$ vs S&P 500"],
                    [[r["ticker"], _m(r["value"]), r["since"], _p(r["ret"]), _p(r["sp"]), _m(r["ahead"])]
                     for r in sorted((r for r in B["rows"] if "ret" in r), key=lambda r: r["ahead"])])
    if PB:
        add(f"Home & rental vs the S&P 500 (every dated cash flow into/out of the property vs the same cash in the S&P 500, "
            f"total return with {PB['yield'] * 100:.1f}% dividend yield): net cash put in {_m(PB['net_in'])}; estimated equity "
            f"{_m(PB['equity'])} vs {_m(PB['sp500'])} in the S&P 500 ({_m(PB['ahead'])}); yearly return "
            f"{_p(PB['irr'])} vs {_p(PB['sp_irr'])}."
            + f" Bought {PB['since']}, remodel {PB['improvements']}"
            + (f", mortgage {PB['loan_month']} (cash back out)" if PB["loan_month"] else "") + "."
            + (" PRELIMINARY: some of these dates are assumed." if PB["assumed_purchase_month"] or PB["assumed_improvements_month"] else ""))
        add("")

    add("## Short-term rental")
    if R["months"]:
        A2 = R["avg"]
        add(f"Measured from {_ym(R['since'])}" + (" (setup months before that are excluded)" if R["setup_excluded"] else "")
            + f", {R['n_months']} full months. Monthly averages: revenue {_m(A2.get('revenue'))} (Airbnb {_m(A2.get('Airbnb'))}, "
            f"VRBO {_m(A2.get('VRBO'))}), operating costs {_m(A2.get('operating'))}, mortgage {_m(A2.get('mortgage'))} "
            f"(interest {_m(A2.get('interest'))}, principal {_m(A2.get('principal'))}, escrow {_m(A2.get('escrow'))}), "
            f"cash flow {_m(A2.get('cash_flow'))}. Break-even revenue ≈ {_m(R['breakeven'])}/month. "
            + ("These months include no winter yet; Dec–Mar revenue is expected to be lower." if R["n_months"] < 12 else ""))
        add("")
        L += _table(["Month", "Revenue", "Operating", "Mortgage", "Cash flow"],
                    [[_ym(m["month"]), _m(m["revenue"]), _m(m["operating"]), _m(m["mortgage"]), _m(m["cash_flow"])]
                     for m in R["months"]])
    P = R.get("property")
    if P:
        add(f"Home value ≈ {_m(P['value'])} (estimate: {_m(P['anchor'])} appraisal in {P['anchor_month']} moved by the "
            f"Zillow ZIP home value index, latest {P['as_of']}); bought for {_m(P['purchase'])}. Mortgage ≈ {_m(P['loan'])} "
            f"(amortization estimate at {P['rate'] * 100:.2f}%, P&I {_m(P['pi'])}/mo); equity ≈ {_m(P['equity'])}, LTV {_p(P['ltv'])}.")
        add("")

    # ---- taxes
    T = d["taxes"]
    add(f"## Taxes ({T['year']})")
    for r in T["room"]:
        add(f"- {r['name']}: " + (f"{_m(r['done'])} of {_m(r['limit'])}" if r.get("done") is not None
                                  else f"limit {_m(r['limit'])}, contributions unknown") + ".")
    if T["losses"]:
        add(f"- Harvestable losses in taxable accounts: {_m(T['loss_total'])} ("
            + ", ".join(f"{x['ticker']} {_m(x['unrealized_gain'])}" for x in T["losses"]) + ").")
    if T["dividends"]:
        add(f"- Taxable dividends and fund distributions this year: {_m(T['dividends'])} (reinvested, so not in cash income; "
            "reported on 1099-DIV).")
    if T["taxable_sales"]:
        add(f"- Sales in taxable accounts this year: {_m(T['taxable_sales'])} of proceeds (gains or losses go on the return).")
    if T["refunds"]:
        add("- Federal refunds: " + ", ".join(f"{r['year']} {_m(r['amount'])}" for r in T["refunds"]) + ".")
    add(f"- Rental costs for Schedule E since {_ym(R['schedule_e_from'])}: {_m(R['schedule_e_total'])} (estimated; mortgage "
        "interest, escrow, depreciation and operating costs).")
    Dp = R.get("depreciation")
    if Dp:
        add(f"- Rental depreciation (estimate): {_m(Dp['basis'])} building basis (purchase {_m(Dp['price'])} + closing "
            f"{_m(Dp['closing'])}, {_p(Dp['land_share'])} assumed land, plus {_m(Dp['improvements'])} improvements) over "
            f"{Dp['years']:g} years from {Dp['in_service']} = {_m(Dp['annual'])}/yr. A cost segregation study could move "
            f"roughly {_m(Dp['costseg_low'])}–{_m(Dp['costseg_high'])} into early-year deductions; with average stays under "
            "7 days and material participation, rental losses may offset W-2 income. CPA to confirm.")
    add("")

    # ---- gaps
    add("## Known gaps and estimates")
    gaps = []
    if A["not_itemized"]:
        gaps.append("Some investment accounts report balances but not positions: " + "; ".join(A["not_itemized"]) + ".")
    if P:
        gaps.append("Home value and mortgage balance are estimates (see Short-term rental). Real statement figures would make them exact.")
    if not st.get("autoloan.balance"):
        gaps.append("Auto loan balance and rate are not tracked; only the monthly payment is visible.")
    if not d["cards"]["products_known"]:
        gaps.append("Credit card products (reward rates) are unknown, so rewards optimization is not computed.")
    if any(r.get("done") is None for r in T["room"]):
        gaps.append("401(k) and IRA contributions this year are unknown (not visible in bank data).")
    gaps.append("Payroll-side savings (401(k), employer match, RSU vests, HSA) are not in income or savings figures.")
    gaps += audit.lines([f for f in audit.run(conn) if f["check"] != "No positions"])  # positions covered above
    add("\n".join(f"- {g}" for g in gaps))
    add("")

    # ---- settings
    add("## Owner's settings")
    L += _table(["Setting", "Value", "Meaning"],
                [[k, int(v) if isinstance(v, float) and v.is_integer() else v, planning.SETTINGS[k][1]]
                 for k, v in sorted(st.items())
                 if v not in (None, "") and k in planning.SETTINGS and not k.startswith("card.")])

    # ---- notes
    add("## Notes from the owner")
    body = notes.split("\n\n", 2)[-1].strip() if notes.startswith("# Notes") else notes.strip()
    add(body or "_None yet._")
    add("")
    return "\n".join(L)


def notes_path(ctx: Path) -> Path:
    return ctx / "notes.md"


def add_note(ctx: Path, text: str) -> str:
    p = notes_path(ctx)
    ctx.mkdir(parents=True, exist_ok=True)
    if not p.exists():
        p.write_text(NOTES_TEMPLATE)
        p.chmod(0o600)
    line = f"- {date.today().isoformat()}: {' '.join(text.split())}\n"
    with p.open("a") as f:
        f.write(line)
    return line.strip()


def write(conn: sqlite3.Connection, ctx: Path) -> Path:
    """Regenerate the whole folder. Returns the CONTEXT.md path."""
    (ctx / "csv").mkdir(parents=True, exist_ok=True)
    (ctx / "history").mkdir(parents=True, exist_ok=True)
    np = notes_path(ctx)
    if not np.exists():
        np.write_text(NOTES_TEMPLATE)
    schema = ["# Data files", "", "CSV exports of the ledger, regenerated every sync. Dates are YYYY-MM-DD; "
              "amounts are US dollars.", ""]
    for name, (sql, desc) in CSVS.items():
        if callable(sql):
            cols, data = sql(conn)
        else:
            cur = conn.execute(sql)
            cols, data = [c[0] for c in cur.description], cur.fetchall()
        with (ctx / "csv" / f"{name}.csv").open("w", newline="") as f:
            w = csv.writer(f)
            w.writerow(cols)
            w.writerows(data)
        schema += [f"## csv/{name}.csv", desc, "", "Columns: " + ", ".join(f"`{c}`" for c in cols), ""]
    (ctx / "SCHEMA.md").write_text("\n".join(schema))
    text = build(conn, np.read_text())
    out = ctx / "CONTEXT.md"
    out.write_text(text)
    today = date.today()
    monday = date.fromordinal(today.toordinal() - today.weekday())
    (ctx / "history" / f"CONTEXT-week-of-{monday.isoformat()}.md").write_text(text)
    for p in ctx.rglob("*"):
        if p.is_file():
            p.chmod(0o600)
    return out
