"""Synthetic 18-month dataset so you can try every view and the MCP server before linking banks.
Usage: FIN_DB=data/demo/demo.db uv run fin demo"""

from __future__ import annotations

import random
import sqlite3
from datetime import date, timedelta

from . import db, property, weekly
from .categorize import categorize_all, load_rules
from .config import Settings
from .insights import detect_recurring

ACCOUNTS = [
    ("demo:chk", "Chase", "Total Checking", "depository", "checking"),
    ("demo:sav", "Chase", "Savings", "depository", "savings"),
    ("demo:amex", "American Express", "Gold Card", "credit", "credit card"),
    ("demo:csp", "Chase", "Sapphire Preferred", "credit", "credit card"),
    ("demo:schwab", "Charles Schwab", "Individual Brokerage", "investment", "brokerage"),
    ("demo:fid401k", "Fidelity", "401(k)", "investment", "401k"),
]


# A made-up short-term rental, so its pages have something to show.
RENTAL_SETTINGS = {"home.zip": "00000", "home.purchase_price": 465000, "home.closing_costs": 9000, "home.improvements": 30000,
                   "home.anchor_value": 520000, "mortgage.principal": 372000, "mortgage.rate": 6.25, "mortgage.term_months": 360,
                   "savings.monthly_target": 1500}
ESCROW = 480


def _month_back(today: date, n: int) -> str:
    m = today.year * 12 + today.month - 1 - n
    return f"{m // 12}-{m % 12 + 1:02d}"


def _rental(conn: sqlite3.Connection, today: date, start: date, months: int) -> list[tuple]:
    """Settings, made-up index series and bookings for the rental; returns its (date, amount, description) rows."""
    rnd = random.Random(11)
    for t in ("rental_stays", "weekly_scores", "home_index", "market_prices"):
        conn.execute(f"DELETE FROM {t}")
    first = _month_back(today, months)
    for k, v in {**RENTAL_SETTINGS, "home.purchase_month": _month_back(today, months + 2), "home.anchor_month": first,
                 "mortgage.first_payment": first, "rental.start_month": _month_back(today, months - 2)}.items():
        db.set_setting(conn, k, v)
    conn.executemany("INSERT INTO home_index(region, month, value) VALUES ('00000', ?, ?)",
                     [(_month_back(today, n), 500000 * 1.0025 ** (months + 3 - n)) for n in range(months + 3, 0, -1)])
    px, d = 5000.0, start - timedelta(days=100)
    while d <= today:
        if d.weekday() < 5:
            px *= 1 + rnd.gauss(0.0004, 0.008)
            conn.execute("INSERT INTO market_prices(series, date, value) VALUES ('SP500', ?, ?)", (d.isoformat(), round(px, 2)))
        d += timedelta(days=1)

    rows, pay = [], property.loan_terms(conn)["payment"] + ESCROW
    d = start
    while d <= today:
        if d.day == 2:
            rows.append((d, -pay, "EXAMPLE HOME LOANS MTGE PAYMT"))
        if d.day == 11:
            rows.append((d, -rnd.uniform(60, 150), "RENTAL SUPPLIES STORE"))
        d += timedelta(days=1)
    d = start + timedelta(days=9)
    while d <= today + timedelta(days=60):
        summer = d.month in (6, 7, 8, 9)
        nights, rate = rnd.randint(2, 5), rnd.uniform(235, 290) if summer else rnd.uniform(185, 235)
        out, site = d + timedelta(days=nights), rnd.choice(["Airbnb", "Airbnb", "VRBO"])
        payout = round(nights * rate + 90, 2)
        status = "Complete" if out <= today else "Current" if d <= today else "Upcoming"
        booked = min(d - timedelta(days=rnd.randint(4, 50)), today)
        conn.execute("""INSERT INTO rental_stays(listing, platform, status, booked_on, check_in, check_out, payout, party_size, review)
                        VALUES ('Guest House',?,?,?,?,?,?,?,?)""",
                     (site, status, booked.isoformat(), d.isoformat(), out.isoformat(), payout, rnd.randint(1, 5),
                      rnd.choice([5, 5, 5, 4]) if status == "Complete" else None))
        if d + timedelta(days=1) <= today:
            rows.append((d + timedelta(days=1), payout, "AIRBNB PAYMENTS DEMO" if site == "Airbnb" else "VRBO PAYOUT DEMO"))
        if out <= today:
            rows.append((out, -95.0, "TURNO CLEANING"))
        d = out + timedelta(days=rnd.randint(0, 3) if summer else rnd.randint(1, 5) if d <= today else rnd.randint(4, 12))
    return rows


def build(conn: sqlite3.Connection, settings: Settings, months: int = 18, seed: int = 7, rental: bool = False) -> None:
    rnd = random.Random(seed)
    for t in ("transactions", "balance_snapshots", "holdings_snapshots", "investment_transactions",
              "securities", "accounts", "connections", "recurring_charges", "budgets", "category_overrides"):
        conn.execute(f"DELETE FROM {t}")
    cid = conn.execute("""INSERT INTO connections(provider, institution_name, provider_item_id, access_token_enc,
                          products, status, last_synced_at) VALUES ('demo','Demo Bank','demo',x'00','',
                          'disabled', datetime('now'))""").lastrowid
    for aid, inst, name, typ, sub in ACCOUNTS:
        conn.execute("""INSERT INTO accounts(id, connection_id, institution_name, name, type, subtype, is_taxable)
                        VALUES (?,?,?,?,?,?,?)""", (aid, cid, inst, name, typ, sub,
                                                    {"brokerage": 1, "401k": 0}.get(sub)))

    today = date.today()
    first = today.year * 12 + today.month - 1 - months          # exactly `months` calendar months back
    start = date(first // 12, first % 12 + 1, 1)
    txns: list[tuple] = []
    n = 0

    def add(d: date, acct: str, amt: float, desc: str, pending: bool = False):
        nonlocal n
        n += 1
        txns.append((f"demo:t{n}", acct, d.isoformat(), round(amt, 2), desc, int(pending)))

    d = start
    while d <= today:
        dom, wd = d.day, d.weekday()
        months_in = (d.year - start.year) * 12 + d.month - start.month
        raise_factor = 1.06 if months_in >= 12 else 1.0
        if wd == 4 and ((d - start).days // 7) % 2 == 0:
            add(d, "demo:chk", 3850 * raise_factor, "ACME CORP PAYROLL DIR DEP")
        if dom == 1:
            add(d, "demo:chk", -2650, "BRIDGEVIEW APARTMENTS RENT ACH")
            add(d, "demo:chk", -1000, "SCHWAB BROKERAGE MONEYLINK TRANSFER")
            add(d, "demo:schwab", 1000, "MONEYLINK DEPOSIT FROM CHASE")
            add(d, "demo:chk", -500, "ONLINE TRANSFER TO SAV ...4521")
            add(d, "demo:sav", 500, "ONLINE TRANSFER FROM CHK ...9921")
        if dom == 3:
            add(d, "demo:amex", -(15.49 if months_in < months - 3 else 17.99), "NETFLIX.COM LOS GATOS CA")
            add(d, "demo:csp", -11.99, "SPOTIFY USA")
        if dom == 5:
            add(d, "demo:chk", -rnd.uniform(70, 140), "CITY ENERGY BILLPAY")
            add(d, "demo:csp", -80, "COMCAST XFINITY INTERNET")
        if dom == 8:
            add(d, "demo:amex", -52.0, "EQUINOX #221 NEW YORK NY" if months_in < months - 5 else "CLIMBING GYM MEMBERSHIP")
        if dom == 12:
            add(d, "demo:csp", -20.0, "CLAUDE.AI SUBSCRIPTION")
            add(d, "demo:csp", -2.99, "APPLE.COM/BILL ICLOUD")
        if dom == 20:
            add(d, "demo:csp", -138.0, "GEICO AUTO INSURANCE")
        if wd in (5, 6) or rnd.random() < 0.15:
            add(d, "demo:amex", -rnd.uniform(60, 190), rnd.choice(["WHOLE FOODS MKT #10234", "TRADER JOE'S #131", "SAFEWAY #5843"]))
        if rnd.random() < 0.35 + (0.15 if months_in >= 12 else 0):
            add(d, "demo:amex", -rnd.uniform(18, 120), rnd.choice(
                ["TST* CORNER CAFE", "SQ *TACO TRUCK", "DOORDASH*THAI KITCHEN", "UBER EATS", "GARDEN RESTAURANT",
                 "TST* BRICK OVEN PIZZA"]))
        if wd < 5 and rnd.random() < 0.55:
            add(d, "demo:csp", -rnd.uniform(4.5, 7.8), rnd.choice(["STARBUCKS STORE 1234", "SQ *ESPRESSO BAR"]))
        if rnd.random() < 0.12:
            add(d, "demo:csp", -rnd.uniform(9, 35), "UBER *TRIP HELP.UBER.COM")
        if rnd.random() < 0.18:
            add(d, "demo:csp", -rnd.uniform(15, 160), rnd.choice(["AMAZON.COM*2K4L1", "AMZN MKTP US*9X8", "TARGET 00012345"]))
        if rnd.random() < 0.04:
            add(d, "demo:chk", -rnd.uniform(40, 200), "VENMO PAYMENT 102938")
        if dom == 27:  # pay off cards in full
            for card in ("demo:amex", "demo:csp"):
                owed = round(-sum(t[3] for t in txns if t[1] == card), 2)
                if owed > 0:
                    add(d, "demo:chk", -owed, "AMEX EPAYMENT ACH PMT" if card == "demo:amex" else "CHASE CREDIT CRD AUTOPAY")
                    add(d, card, owed, "AUTOPAY PAYMENT - THANK YOU")
        d += timedelta(days=1)

    for ago in (65, 35, 5):                                       # new recurring, whatever today's date is
        add(today - timedelta(days=ago), "demo:amex", -24.99, "PELOTON DIGITAL MEMBERSHIP")
    add(today - timedelta(days=12), "demo:csp", -1849.0, "DELTA AIR LINES ATL")             # big trip
    add(today - timedelta(days=9), "demo:csp", -1150.0, "MARRIOTT LISBON")
    add(today - timedelta(days=40), "demo:amex", -39.0, "FOREIGN TRANSACTION FEE")
    add(today - timedelta(days=70), "demo:chk", -35.0, "OVERDRAFT FEE")
    add(today - timedelta(days=1), "demo:amex", -64.2, "GARDEN RESTAURANT", pending=True)

    if rental:
        txns += [(f"demo:r{i}", "demo:chk", d.isoformat(), round(amt, 2), desc, 0)
                 for i, (d, amt, desc) in enumerate(_rental(conn, today, start, months))]
    conn.executemany("""INSERT INTO transactions(id, account_id, posted_date, amount, description, is_pending)
                        VALUES (?,?,?,?,?,?)""", txns)

    # Daily balances (cash from flows; investments grow with noise)
    bals = {"demo:chk": 9000.0, "demo:sav": 18000.0, "demo:amex": 0.0, "demo:csp": 0.0}
    inv = {"demo:schwab": 52000.0, "demo:fid401k": 88000.0}
    by_day: dict[str, list[tuple]] = {}
    for t in txns:
        by_day.setdefault(t[2], []).append(t)
    d, snaps = start, []
    while d <= today:
        for t in by_day.get(d.isoformat(), []):
            if t[1] in bals:
                bals[t[1]] += t[3] if t[1] in ("demo:chk", "demo:sav") else -t[3]
            elif t[1] == "demo:schwab":
                inv[t[1]] += t[3]
        if d.day == 15 or d.day == 30:
            inv["demo:fid401k"] += 950
        for k in inv:
            inv[k] *= 1 + rnd.gauss(0.0003, 0.008)
        for k, v in {**bals, **inv}.items():
            snaps.append((k, d.isoformat(), round(v, 2), None, 15000.0 if k in ("demo:amex", "demo:csp") else None))
        d += timedelta(days=1)
    conn.executemany("INSERT INTO balance_snapshots(account_id, snapshot_date, current, available, credit_limit) VALUES (?,?,?,?,?)", snaps)

    secs = [("demo:VTI", "VTI", "Vanguard Total Stock Market ETF", "etf", 0), ("demo:VXUS", "VXUS", "Vanguard Total Intl ETF", "etf", 0),
            ("demo:NVDA", "NVDA", "NVIDIA Corp", "equity", 0), ("demo:ARKK", "ARKK", "ARK Innovation ETF", "etf", 0),
            ("demo:SWVXX", "SWVXX", "Schwab Value Advantage Money Fund", "cash", 1),
            ("demo:FFFHX", "FFFHX", "Fidelity Freedom 2050", "mutual fund", 0)]
    conn.executemany("INSERT INTO securities(id, ticker, name, type, is_cash_equivalent) VALUES (?,?,?,?,?)", secs)
    s_total, f_total = inv["demo:schwab"], inv["demo:fid401k"]
    holds = [("demo:schwab", "demo:VTI", 0.40, 0.85), ("demo:schwab", "demo:VXUS", 0.12, 1.05),
             ("demo:schwab", "demo:NVDA", 0.22, 0.45), ("demo:schwab", "demo:ARKK", 0.08, 1.60),
             ("demo:schwab", "demo:SWVXX", 0.18, 1.0), ("demo:fid401k", "demo:FFFHX", 1.0, 0.8)]
    for acct, sec, w, basis_ratio in holds:
        val = (s_total if acct == "demo:schwab" else f_total) * w
        conn.execute("INSERT INTO holdings_snapshots VALUES (?,?,?,?,?,?,?)",
                     (acct, sec, today.isoformat(), round(val / 100, 3), 100, round(val, 2), round(val * basis_ratio, 2)))
    for m in range(months):
        dd = (today.replace(day=1) - timedelta(days=30 * m)).replace(day=1)
        conn.execute("INSERT INTO investment_transactions VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                     (f"demo:i{m}", "demo:schwab", None, dd.isoformat(), "MoneyLink deposit", "cash", "deposit",
                      None, None, -1000, 0))
        if m % 3 == 0:
            conn.execute("INSERT INTO investment_transactions VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                         (f"demo:d{m}", "demo:schwab", "demo:VTI", (dd + timedelta(days=24)).isoformat(),
                          "VTI dividend", "cash", "dividend", None, None, -round(s_total * 0.004, 2), 0))

    conn.executemany("INSERT INTO budgets(category, monthly_limit) VALUES (?, ?)",
                     [("Dining", 700), ("Groceries", 1500), ("Shopping", 600), ("Coffee", 90)])
    categorize_all(conn, load_rules(settings.rules_file))
    if rental:
        conn.execute("UPDATE transactions SET scope = 'rental' WHERE id LIKE 'demo:r%'")
        conn.execute("UPDATE transactions SET category = 'Home' WHERE id LIKE 'demo:r%' AND category NOT IN ('Rental Income', 'Housing')")
        db.set_budget(conn, "Travel", 4000, "year")
        property.update(conn, fetch=False)
    detect_recurring(conn)
    if rental:
        weekly.record(conn)
    conn.commit()
