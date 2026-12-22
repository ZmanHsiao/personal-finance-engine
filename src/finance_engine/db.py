"""SQLite ledger: connection helpers, schema migrations, backups.

Sign convention everywhere: transactions.amount < 0 is money OUT, > 0 is money IN,
for every account type (cards included). Provider adapters normalize to this.
"""

from __future__ import annotations

import sqlite3
from datetime import datetime
from pathlib import Path

from .views import VIEWS_SQL

SCHEMA_V1 = """
CREATE TABLE IF NOT EXISTS connections (
    id                 INTEGER PRIMARY KEY,
    provider           TEXT NOT NULL,              -- teller | plaid
    institution_name   TEXT NOT NULL,
    provider_item_id   TEXT NOT NULL,              -- Teller enrollment id / Plaid item id
    access_token_enc   BLOB NOT NULL,              -- Fernet-encrypted, never exposed to queries
    products           TEXT NOT NULL DEFAULT '',   -- comma list, e.g. transactions,investments
    cursor             TEXT,                       -- Plaid /transactions/sync cursor
    status             TEXT NOT NULL DEFAULT 'active',  -- active | reauth_required | error | disabled
    last_error         TEXT,
    last_synced_at     TEXT,
    created_at         TEXT NOT NULL DEFAULT (datetime('now')),
    UNIQUE (provider, provider_item_id)
);

CREATE TABLE IF NOT EXISTS accounts (
    id                 TEXT PRIMARY KEY,           -- '<provider>:<provider account id>'
    connection_id      INTEGER NOT NULL REFERENCES connections(id),
    institution_name   TEXT NOT NULL,
    name               TEXT NOT NULL,
    official_name      TEXT,
    type               TEXT NOT NULL,              -- depository | credit | investment | loan | other
    subtype            TEXT,                       -- checking, savings, credit card, brokerage, ira, 401k...
    mask               TEXT,
    currency           TEXT NOT NULL DEFAULT 'USD',
    is_taxable         INTEGER,                    -- investment accounts: 1 taxable, 0 tax-advantaged
    sign_flip          INTEGER NOT NULL DEFAULT 0, -- internal: provider sign correction
    is_active          INTEGER NOT NULL DEFAULT 1,
    updated_at         TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS transactions (
    id                 TEXT PRIMARY KEY,           -- '<provider>:<provider txn id>'
    account_id         TEXT NOT NULL REFERENCES accounts(id),
    posted_date        TEXT NOT NULL,              -- YYYY-MM-DD
    authorized_date    TEXT,
    amount             REAL NOT NULL,              -- <0 out, >0 in
    currency           TEXT NOT NULL DEFAULT 'USD',
    description        TEXT NOT NULL,              -- raw bank description
    merchant_raw       TEXT,                       -- provider merchant/counterparty name
    merchant           TEXT,                       -- cleaned merchant name
    provider_category  TEXT,
    category           TEXT NOT NULL DEFAULT 'Uncategorized',
    category_source    TEXT,                       -- override | rule | provider | transfer | default
    is_pending         INTEGER NOT NULL DEFAULT 0,
    is_transfer        INTEGER NOT NULL DEFAULT 0,
    tags               TEXT NOT NULL DEFAULT '',
    notes              TEXT,
    raw_json           TEXT,
    first_seen_at      TEXT NOT NULL DEFAULT (datetime('now')),
    updated_at         TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS ix_txn_date ON transactions(posted_date);
CREATE INDEX IF NOT EXISTS ix_txn_account ON transactions(account_id, posted_date);
CREATE INDEX IF NOT EXISTS ix_txn_merchant ON transactions(merchant);

CREATE TABLE IF NOT EXISTS category_overrides (     -- manual / agent decisions survive recategorization
    transaction_id     TEXT PRIMARY KEY,
    category           TEXT NOT NULL,
    note               TEXT,
    created_at         TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS categories (             -- synced from rules.yaml
    name               TEXT PRIMARY KEY,
    grp                TEXT NOT NULL                -- Essential | Lifestyle | Financial | Income | Excluded
);

CREATE TABLE IF NOT EXISTS budgets (
    category           TEXT PRIMARY KEY,
    monthly_limit      REAL NOT NULL,
    updated_at         TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS balance_snapshots (
    account_id         TEXT NOT NULL REFERENCES accounts(id),
    snapshot_date      TEXT NOT NULL,
    current            REAL,                        -- as reported (cards/loans: amount owed, positive)
    available          REAL,
    credit_limit       REAL,
    PRIMARY KEY (account_id, snapshot_date)
);

CREATE TABLE IF NOT EXISTS securities (
    id                 TEXT PRIMARY KEY,
    ticker             TEXT,
    name               TEXT,
    type               TEXT,                        -- equity | etf | mutual fund | fixed income | cash | cryptocurrency | derivative | other
    close_price        REAL,
    close_price_as_of  TEXT,
    is_cash_equivalent INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS holdings_snapshots (
    account_id         TEXT NOT NULL REFERENCES accounts(id),
    security_id        TEXT NOT NULL REFERENCES securities(id),
    snapshot_date      TEXT NOT NULL,
    quantity           REAL,
    price              REAL,
    value              REAL,
    cost_basis         REAL,
    PRIMARY KEY (account_id, security_id, snapshot_date)
);

CREATE TABLE IF NOT EXISTS investment_transactions (
    id                 TEXT PRIMARY KEY,
    account_id         TEXT NOT NULL REFERENCES accounts(id),
    security_id        TEXT,
    date               TEXT NOT NULL,
    name               TEXT,
    type               TEXT,                        -- buy | sell | cash | fee | transfer | cancel
    subtype            TEXT,                        -- dividend, contribution, deposit, ...
    quantity           REAL,
    price              REAL,
    amount             REAL,                        -- Plaid convention kept: >0 cash out of account
    fees               REAL
);

CREATE TABLE IF NOT EXISTS recurring_charges (      -- rebuilt by insights.detect_recurring
    merchant           TEXT PRIMARY KEY,
    category           TEXT,
    cadence            TEXT,                        -- weekly | monthly | quarterly | annual
    typical_amount     REAL,
    last_amount        REAL,
    previous_amount    REAL,                        -- amount before the most recent price change
    price_changed_on   TEXT,
    last_date          TEXT,
    next_expected      TEXT,
    occurrences        INTEGER,
    annualized_cost    REAL,
    first_seen         TEXT,
    status             TEXT                         -- active | possibly_cancelled
);

CREATE TABLE IF NOT EXISTS sync_runs (
    id                 INTEGER PRIMARY KEY,
    connection_id      INTEGER,
    started_at         TEXT NOT NULL,
    finished_at        TEXT,
    status             TEXT,
    added              INTEGER DEFAULT 0,
    modified           INTEGER DEFAULT 0,
    removed            INTEGER DEFAULT 0,
    error              TEXT
);

CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT);
"""

SCHEMA_V2 = """
-- Which "book" a transaction belongs to: personal, or e.g. 'rental' (see scopes in rules.yaml)
ALTER TABLE transactions ADD COLUMN scope TEXT NOT NULL DEFAULT 'personal';
CREATE INDEX IF NOT EXISTS ix_txn_scope ON transactions(scope, posted_date);
"""

SCHEMA_V3 = """
-- provider = reported by the bank; backfill = reconstructed from transactions (history.py)
ALTER TABLE balance_snapshots ADD COLUMN source TEXT NOT NULL DEFAULT 'provider';
"""

SCHEMA_V4 = """
-- 0 = shown but not counted in net worth (e.g. an RSU account holding unvested shares)
ALTER TABLE accounts ADD COLUMN in_net_worth INTEGER NOT NULL DEFAULT 1;
-- Monthly home price index (Zillow ZHVI by ZIP) used to estimate the property's value
CREATE TABLE IF NOT EXISTS home_index (
    region             TEXT NOT NULL,
    month              TEXT NOT NULL,               -- YYYY-MM
    value              REAL NOT NULL,
    PRIMARY KEY (region, month)
);
"""

SCHEMA_V5 = """
-- One row per week (Monday start). Flows are recomputed every sync; balances are frozen as of the
-- week's last sync (earlier weeks are filled from daily snapshots where they exist).
CREATE TABLE IF NOT EXISTS weekly_scores (
    week_start         TEXT PRIMARY KEY,            -- Monday, YYYY-MM-DD
    net_worth          REAL,
    reachable          REAL,                        -- cash after cards + sellable investments
    retirement         REAL,
    home_equity        REAL,
    net_cash           REAL,                        -- cash minus card balances
    income             REAL,                        -- personal income that week
    spend              REAL,                        -- personal spending that week
    rental_net         REAL,                        -- rental revenue minus rental costs that week
    invested           REAL,                        -- moved from bank accounts into investments
    updated_at         TEXT
);
"""

SCHEMA_V6 = """
-- Daily market series used as benchmarks (e.g. the S&P 500 index from FRED).
CREATE TABLE IF NOT EXISTS market_prices (
    series             TEXT NOT NULL,               -- e.g. SP500
    date               TEXT NOT NULL,
    value              REAL NOT NULL,
    PRIMARY KEY (series, date)
);
"""

SCHEMA_V7 = """
-- Short-term rental stays (one row per booking), imported from the rental's own books with
-- `fin stays import`. No guest names: only what the business numbers need.
CREATE TABLE IF NOT EXISTS rental_stays (
    id                 INTEGER PRIMARY KEY,
    listing            TEXT NOT NULL,               -- e.g. Basement, Full House
    platform           TEXT NOT NULL,               -- Airbnb, VRBO, Direct
    status             TEXT NOT NULL,               -- Complete, Current, Upcoming, Cancelled
    booked_on          TEXT,
    check_in           TEXT NOT NULL,
    check_out          TEXT NOT NULL,
    payout             REAL NOT NULL,               -- net payout to the host (after platform fees)
    refunded           INTEGER NOT NULL DEFAULT 0,  -- 1 = cancelled and the payout was refunded
    party_size         INTEGER,
    pets               INTEGER,
    purpose            TEXT,
    review             REAL                         -- the guest's star rating of the stay
);
"""

SCHEMA_V8 = """
-- Budgets are monthly (everyday spending) or yearly (rare, bigger spending such as travel).
-- For a yearly budget, monthly_limit holds the amount for the whole calendar year.
ALTER TABLE budgets ADD COLUMN period TEXT NOT NULL DEFAULT 'month';
"""

MIGRATIONS: list[str] = [SCHEMA_V1, SCHEMA_V2, SCHEMA_V3, SCHEMA_V4, SCHEMA_V5, SCHEMA_V6, SCHEMA_V7, SCHEMA_V8]


def connect(path: Path) -> sqlite3.Connection:
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA busy_timeout=30000")
    migrate(conn)
    return conn


def migrate(conn: sqlite3.Connection) -> None:
    version = conn.execute("PRAGMA user_version").fetchone()[0]
    for i, sql in enumerate(MIGRATIONS[version:], start=version + 1):
        conn.executescript(sql)
        conn.execute(f"PRAGMA user_version={i}")
    # Views are cheap and always rebuilt so view edits ship without a migration.
    conn.executescript(VIEWS_SQL)
    conn.commit()


# ---- settings (stored in the db, which is gitignored: personal numbers never reach git) ----

def get_setting(conn: sqlite3.Connection, key: str, default=None):
    row = conn.execute("SELECT value FROM meta WHERE key=?", (f"setting:{key}",)).fetchone()
    if row is None:
        return default
    v = row[0]
    try:
        return float(v) if any(ch.isdigit() for ch in v) and v.replace(".", "", 1).lstrip("-").isdigit() else v
    except ValueError:
        return v


def set_setting(conn: sqlite3.Connection, key: str, value) -> None:
    if value is None or value == "":
        conn.execute("DELETE FROM meta WHERE key=?", (f"setting:{key}",))
    else:
        conn.execute("INSERT INTO meta(key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                     (f"setting:{key}", str(value)))
    conn.commit()


def all_settings(conn: sqlite3.Connection) -> dict:
    return {k.split(":", 1)[1]: get_setting(conn, k.split(":", 1)[1])
            for (k,) in conn.execute("SELECT key FROM meta WHERE key LIKE 'setting:%' ORDER BY key")}


# ---- budgets -----------------------------------------------------------------------------

MISC = "Misc"   # monthly catch-all: personal lifestyle spending in categories with no budget of their own


def set_budget(conn: sqlite3.Connection, category: str, limit: float | None, period: str = "month") -> None:
    """Create/update a budget (None removes it). period 'month', or 'year' for rare, bigger spending
    (limit = the whole calendar year). Category 'Misc' budgets everything without a budget of its own."""
    if limit is None:
        conn.execute("DELETE FROM budgets WHERE category=?", (category,))
    else:
        if period not in ("month", "year"):
            raise ValueError("period must be 'month' or 'year'")
        known = {r[0] for r in conn.execute("SELECT name FROM categories")} | {MISC}
        if category not in known:
            raise ValueError(f"Unknown category {category!r}. Choose from: {sorted(known)}")
        if category == MISC and period != "month":
            raise ValueError("Misc is a monthly budget")
        conn.execute("""INSERT INTO budgets(category, monthly_limit, period) VALUES (?, ?, ?)
                        ON CONFLICT(category) DO UPDATE SET monthly_limit=excluded.monthly_limit,
                        period=excluded.period, updated_at=datetime('now')""", (category, float(limit), period))
    conn.commit()


# ---- read-only access for the agent ------------------------------------------------------

_SECRET_COLUMNS = {("connections", "access_token_enc")}


def _authorizer(action, arg1, arg2, dbname, source):
    if action == sqlite3.SQLITE_READ and (arg1, arg2) in _SECRET_COLUMNS:
        return sqlite3.SQLITE_IGNORE  # column reads as NULL
    if action in (sqlite3.SQLITE_ATTACH, sqlite3.SQLITE_DETACH):
        return sqlite3.SQLITE_DENY
    if action == sqlite3.SQLITE_PRAGMA and arg1 not in ("table_info", "table_xinfo", "index_list"):
        return sqlite3.SQLITE_DENY
    return sqlite3.SQLITE_OK


def connect_readonly(path: Path) -> sqlite3.Connection:
    if not path.exists():
        connect(path).close()
    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA query_only=ON")
    conn.set_authorizer(_authorizer)
    return conn


# ---- backups -----------------------------------------------------------------------------

def backup(conn: sqlite3.Connection, backups_dir: Path, keep: int = 14) -> Path:
    backups_dir.mkdir(parents=True, exist_ok=True)
    dest = backups_dir / f"ledger-{datetime.now():%Y%m%d}.db"
    target = sqlite3.connect(dest)
    with target:
        conn.backup(target)
    target.close()
    dest.chmod(0o600)
    for old in sorted(backups_dir.glob("ledger-*.db"))[:-keep]:
        old.unlink()
    return dest
