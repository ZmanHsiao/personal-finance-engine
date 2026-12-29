"""Home value and mortgage, tracked as estimated accounts so they flow into net worth.

Banks don't report what a house is worth, and the mortgage servicer isn't linked, so:

* Home value = a known valuation (appraisal) moved forward by the Zillow Home Value Index
  (ZHVI) for the home's ZIP code. Zillow publishes it free, monthly, as a public CSV; the
  download is the whole country, so nothing about you (not even the ZIP) leaves this machine.
* Mortgage balance = a standard amortization schedule from the original principal, rate,
  term and first payment month. Payments are fixed-rate P&I; the rest of each payment is escrow.

Both are written as monthly snapshots on two 'manual' accounts (source='estimate').
Settings live in the db (see `fin set`): home.zip, home.anchor_value, home.anchor_month,
home.purchase_price, mortgage.principal, mortgage.rate, mortgage.term_months, mortgage.first_payment.
"""

from __future__ import annotations

import csv
import sqlite3
from dataclasses import dataclass
from datetime import date, datetime, timedelta

import httpx

from .db import get_setting

ZHVI_URL = ("https://files.zillowstatic.com/research/public_csvs/zhvi/"
            "Zip_zhvi_uc_sfr_tier_0.33_0.67_sm_sa_month.csv")   # single-family homes, mid tier, by ZIP
REFRESH_DAYS = 25                                               # Zillow updates mid-month

HOME_ID, LOAN_ID = "manual:home", "manual:mortgage"


# ---- month helpers --------------------------------------------------------------------------

def _ym(d: date) -> str:
    return f"{d.year:04d}-{d.month:02d}"


def _add_months(ym: str, n: int) -> str:
    y, m = map(int, ym.split("-"))
    m += n
    return f"{y + (m - 1) // 12:04d}-{(m - 1) % 12 + 1:02d}"


def _months_between(a: str, b: str) -> int:
    (ya, ma), (yb, mb) = map(int, a.split("-")), map(int, b.split("-"))
    return (yb - ya) * 12 + (mb - ma)


# ---- home price index -----------------------------------------------------------------------

def refresh_index(conn: sqlite3.Connection, region: str, *, force: bool = False, transport=None) -> int:
    """Download ZHVI and keep only `region`'s row. Cached ~monthly. Returns months stored."""
    key = f"home_index.fetched:{region}"
    row = conn.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
    if row and not force and datetime.fromisoformat(row[0]) > datetime.now() - timedelta(days=REFRESH_DAYS):
        return 0
    header, match = None, None
    with httpx.Client(timeout=120, transport=transport, follow_redirects=True) as client:
        with client.stream("GET", ZHVI_URL) as resp:
            resp.raise_for_status()
            for line in resp.iter_lines():
                if header is None:
                    header = next(csv.reader([line]))
                    zi = header.index("RegionName")
                    continue
                if f",{region}," in line or f',"{region}",' in line:
                    fields = next(csv.reader([line]))
                    if fields[zi] == region:
                        match = fields
                        break
    if not match:
        raise ValueError(f"ZIP {region} not found in Zillow ZHVI")
    rows = [(region, h[:7], float(v)) for h, v in zip(header, match) if h[:2] in ("19", "20") and v]
    conn.executemany("INSERT OR REPLACE INTO home_index(region, month, value) VALUES (?,?,?)", rows)
    conn.execute("INSERT OR REPLACE INTO meta(key, value) VALUES (?, ?)", (key, datetime.now().isoformat()))
    conn.commit()
    return len(rows)


def _zip(conn) -> str | None:
    """home.zip as a 5-digit string (settings parse numbers, which would drop leading zeros)."""
    z = get_setting(conn, "home.zip")
    if z in (None, ""):
        return None
    return str(int(z)).zfill(5) if isinstance(z, float) else str(z)


def home_values(conn: sqlite3.Connection) -> list[tuple[str, float]]:
    """[(YYYY-MM, estimated value)] from the anchor month to the latest index month."""
    region, anchor, anchor_m = (_zip(conn), get_setting(conn, "home.anchor_value"),
                                get_setting(conn, "home.anchor_month"))
    if not (region and anchor and anchor_m):
        return []
    idx = dict(conn.execute("SELECT month, value FROM home_index WHERE region=? ORDER BY month", (region,)).fetchall())
    base = idx.get(str(anchor_m))
    if not base:
        return []
    return [(m, round(float(anchor) * v / base, -2)) for m, v in sorted(idx.items()) if m >= str(anchor_m)]


# ---- mortgage -----------------------------------------------------------------------------

@dataclass
class Payment:
    n: int
    month: str            # YYYY-MM the payment is due
    interest: float
    principal: float
    balance: float        # after this payment


def loan_terms(conn: sqlite3.Connection, prefix: str = "mortgage") -> dict | None:
    p = {k: get_setting(conn, f"{prefix}.{k}") for k in ("principal", "rate", "term_months", "first_payment")}
    if not (p["principal"] and p["rate"] and p["first_payment"]):
        return None
    rate = float(p["rate"])
    p["rate"] = rate / 100 if rate > 1 else rate          # accept 6.5 or 0.065
    p["term_months"] = int(p["term_months"] or 360)
    p["principal"] = float(p["principal"])
    r = p["rate"] / 12
    p["payment"] = round(p["principal"] * r / (1 - (1 + r) ** -p["term_months"]), 2)
    return p


def schedule(terms: dict, through: str | None = None) -> list[Payment]:
    r, bal, out = terms["rate"] / 12, terms["principal"], []
    for n in range(1, terms["term_months"] + 1):
        month = _add_months(str(terms["first_payment"]), n - 1)
        if through and month > through:
            break
        interest = round(bal * r, 2)
        last = n == terms["term_months"]           # the final payment clears any rounding remainder
        principal = round(bal if last else min(bal, terms["payment"] - interest), 2)
        bal = round(bal - principal, 2)
        out.append(Payment(n, month, interest, principal, bal))
    return out


def balance_on(terms: dict, ym: str) -> float:
    """Balance after all payments due in or before month `ym`."""
    paid = [p for p in schedule(terms, through=ym)]
    return paid[-1].balance if paid else terms["principal"]


# ---- write the estimated accounts -------------------------------------------------------------

def _manual_connection(conn: sqlite3.Connection) -> int:
    row = conn.execute("SELECT id FROM connections WHERE provider='manual'").fetchone()
    if row:
        return row[0]
    return conn.execute("""INSERT INTO connections(provider, institution_name, provider_item_id, access_token_enc, status)
                           VALUES ('manual', 'Estimated', 'manual', X'', 'manual')""").lastrowid


def _account(conn, cid, aid, name, typ, subtype):
    conn.execute("""INSERT INTO accounts(id, connection_id, institution_name, name, type, subtype)
                    VALUES (?,?,?,?,?,?)
                    ON CONFLICT(id) DO UPDATE SET name=excluded.name, is_active=1, updated_at=datetime('now')""",
                 (aid, cid, "Estimated", name, typ, subtype))


def update(conn: sqlite3.Connection, *, fetch: bool = True) -> dict:
    """Refresh the index (monthly) and rewrite the estimated home/mortgage snapshots."""
    out = {"home": None, "mortgage": None, "error": None}
    region = _zip(conn)
    if region and fetch:
        try:
            refresh_index(conn, region)
        except Exception as e:  # noqa: BLE001 — never fail a sync over the house price
            out["error"] = f"home index: {e}"
    values, terms = home_values(conn), loan_terms(conn)
    if not values and not terms:
        return out
    cid = _manual_connection(conn)
    today = date.today()
    if values:
        _account(conn, cid, HOME_ID, "Home (estimated value)", "other", "real estate")
        conn.execute("DELETE FROM balance_snapshots WHERE account_id=?", (HOME_ID,))
        rows = [(HOME_ID, f"{m}-01", v) for m, v in values]
        rows.append((HOME_ID, today.isoformat(), values[-1][1]))
        conn.executemany("""INSERT OR REPLACE INTO balance_snapshots(account_id, snapshot_date, current, source)
                            VALUES (?,?,?,'estimate')""", rows)
        out["home"] = values[-1]
    if terms:
        _account(conn, cid, LOAN_ID, "Mortgage (estimated balance)", "loan", "mortgage")
        conn.execute("DELETE FROM balance_snapshots WHERE account_id=?", (LOAN_ID,))
        start = _add_months(str(terms["first_payment"]), -1)
        rows, m = [], start
        while m <= _ym(today):
            rows.append((LOAN_ID, f"{m}-01", balance_on(terms, _add_months(m, -1))))
            m = _add_months(m, 1)
        rows.append((LOAN_ID, today.isoformat(), balance_on(terms, _ym(today))))
        conn.executemany("""INSERT OR REPLACE INTO balance_snapshots(account_id, snapshot_date, current, source)
                            VALUES (?,?,?,'estimate')""", rows)
        out["mortgage"] = rows[-1][2]
    conn.commit()
    return out
