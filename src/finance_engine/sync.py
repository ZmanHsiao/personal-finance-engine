"""Sync engine: pull every active connection, write the ledger, categorize, snapshot."""

from __future__ import annotations

import fcntl
import sqlite3
import traceback
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import date, datetime

from . import crypto
from .db import get_setting
from .categorize import categorize_all, load_rules
from .config import Settings
from .providers import plaid as plaid_p
from .providers import teller as teller_p
from .providers.base import ReauthRequired, SyncResult


@dataclass
class ConnectionReport:
    connection_id: int
    institution: str
    provider: str
    status: str
    added: int = 0
    modified: int = 0
    removed: int = 0
    warnings: list[str] = field(default_factory=list)
    error: str | None = None


@contextmanager
def sync_lock(settings: Settings):
    lock_path = settings.db_path.parent / ".sync.lock"
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with open(lock_path, "w") as f:
        fcntl.flock(f, fcntl.LOCK_EX)          # waits if the timer and the agent collide
        try:
            yield
        finally:
            fcntl.flock(f, fcntl.LOCK_UN)


# ---- connection management -------------------------------------------------------------

def add_connection(conn: sqlite3.Connection, settings: Settings, *, provider: str, institution: str,
                   item_id: str, access_token: str, products: list[str]) -> int:
    enc = crypto.encrypt(settings.key_file, access_token)
    cur = conn.execute(
        """INSERT INTO connections(provider, institution_name, provider_item_id, access_token_enc, products)
           VALUES (?, ?, ?, ?, ?)
           ON CONFLICT(provider, provider_item_id) DO UPDATE SET
             access_token_enc=excluded.access_token_enc, status='active', last_error=NULL
           RETURNING id""",
        (provider, institution, item_id, enc, ",".join(products)))
    cid = cur.fetchone()[0]
    conn.commit()
    return cid


def mark_reconnected(conn: sqlite3.Connection, connection_id: int, new_token: str | None,
                     settings: Settings) -> None:
    if new_token:
        conn.execute("UPDATE connections SET access_token_enc=? WHERE id=?",
                     (crypto.encrypt(settings.key_file, new_token), connection_id))
    conn.execute("UPDATE connections SET status='active', last_error=NULL WHERE id=?", (connection_id,))
    conn.commit()


def access_token(conn: sqlite3.Connection, settings: Settings, connection_id: int) -> str:
    row = conn.execute("SELECT access_token_enc FROM connections WHERE id=?", (connection_id,)).fetchone()
    return crypto.decrypt(settings.key_file, row[0])


# ---- sync ------------------------------------------------------------------------------

def last_sync_age_minutes(conn: sqlite3.Connection) -> float | None:
    row = conn.execute(
        "SELECT MIN(last_synced_at) FROM connections WHERE status IN ('active','error')").fetchone()
    if not row or not row[0]:
        return None
    return (datetime.utcnow() - datetime.fromisoformat(row[0])).total_seconds() / 60


def apply_account_rules(conn: sqlite3.Connection) -> None:
    """Accounts matching setting rsu.unvested_match (default 'rsu') hold unvested stock: shown, not counted."""
    import re
    pat = re.compile(str(get_setting(conn, "rsu.unvested_match", "rsu")), re.I)
    for aid, name in conn.execute("SELECT id, name FROM accounts WHERE type = 'investment'").fetchall():
        conn.execute("UPDATE accounts SET in_net_worth=? WHERE id=?", (0 if pat.search(name or "") else 1, aid))
    conn.commit()


def sync_all(conn: sqlite3.Connection, settings: Settings, only: int | None = None) -> list[ConnectionReport]:
    reports = []
    with sync_lock(settings):
        rows = conn.execute(
            "SELECT * FROM connections WHERE status != 'disabled' AND provider != 'manual'" + (" AND id=?" if only else ""),
            (only,) if only else ()).fetchall()
        for c in rows:
            rep, _ids = _sync_one(conn, settings, c)
            reports.append(rep)
        rules = load_rules(settings.rules_file)
        categorize_all(conn, rules)
        from .insights import detect_recurring    # local import: insights imports views/db
        detect_recurring(conn)
        from .history import backfill_balances
        backfill_balances(conn)
        from . import property as home
        res = home.update(conn)
        if res.get("error"):
            print("warning:", res["error"])
        try:                                        # S&P 500 benchmark (FRED), once a day
            from . import market
            market.refresh(conn)
        except Exception as e:  # noqa: BLE001
            print("warning: S&P 500 download failed:", e)
        apply_account_rules(conn)
        try:                                        # week-by-week record
            from . import weekly
            weekly.record(conn)
        except Exception:  # noqa: BLE001
            traceback.print_exc()
        try:                                        # phone alerts: never fail a sync over them
            from .alerts import run as send_alerts
            send_alerts(conn, settings)
        except Exception:  # noqa: BLE001
            traceback.print_exc()
        conn.commit()
        try:                                        # keep the dashboard current with every sync
            from .dashboard import write
            write(conn, settings.reports_dir / "dashboard.html")
        except Exception:  # noqa: BLE001 — a dashboard bug must never fail a sync
            traceback.print_exc()
        try:                                        # portable brief + CSVs for any AI (data/context/)
            from . import context
            context.write(conn, settings.context_dir)
        except Exception:  # noqa: BLE001
            traceback.print_exc()
    return reports


def _sync_one(conn: sqlite3.Connection, settings: Settings, c: sqlite3.Row) -> tuple[ConnectionReport, list[str]]:
    rep = ConnectionReport(c["id"], c["institution_name"], c["provider"], "active")
    started = datetime.utcnow().isoformat(timespec="seconds")
    run_id = conn.execute("INSERT INTO sync_runs(connection_id, started_at) VALUES (?, ?)",
                          (c["id"], started)).lastrowid
    touched: list[str] = []
    try:
        token = access_token(conn, settings, c["id"])
        initial = c["last_synced_at"] is None
        if c["provider"] == "teller":
            flips = {r["id"].split(":", 1)[1]: r["sign_flip"] for r in conn.execute(
                "SELECT id, sign_flip FROM accounts WHERE connection_id=?", (c["id"],))}
            client = teller_p.TellerClient(token, settings.teller_env, settings.teller_cert, settings.teller_key)
            try:
                res, flips = teller_p.fetch(client, initial=initial, sign_flips=flips)
            finally:
                client.close()
        elif c["provider"] == "plaid":
            client = plaid_p.PlaidClient(settings.plaid_client_id, settings.plaid_secret, settings.plaid_env)
            try:
                # Backfill 2 years of investment history until some has actually been stored:
                # Plaid often has none ready at link time.
                inv_backfill = initial or conn.execute(
                    """SELECT 1 FROM investment_transactions i JOIN accounts a ON a.id = i.account_id
                       WHERE a.connection_id = ? AND i.date < date('now', '-60 day') LIMIT 1""",
                    (c["id"],)).fetchone() is None
                res = plaid_p.fetch(client, token, cursor=c["cursor"],
                                    products=set(filter(None, c["products"].split(","))), initial=inv_backfill)
            finally:
                client.close()
            flips = {}
        else:
            raise ValueError(f"unknown provider {c['provider']}")
        touched, rep.added, rep.modified, rep.removed = write_result(conn, c, res, flips)
        rep.warnings = res.warnings
        conn.execute(
            "UPDATE connections SET status='active', last_error=?, last_synced_at=?, cursor=COALESCE(?, cursor) WHERE id=?",
            ("warning: " + "; ".join(res.warnings) if res.warnings else None,
             datetime.utcnow().isoformat(timespec="seconds"), res.new_cursor, c["id"]))
    except ReauthRequired as e:
        conn.rollback()
        rep.status, rep.error = "reauth_required", str(e)
        conn.execute("UPDATE connections SET status='reauth_required', last_error=? WHERE id=?", (str(e), c["id"]))
    except Exception as e:  # noqa: BLE001 — one bad bank must not stop the others
        conn.rollback()
        rep.status, rep.error = "error", f"{type(e).__name__}: {e}"
        conn.execute("UPDATE connections SET status='error', last_error=? WHERE id=?", (rep.error, c["id"]))
        traceback.print_exc()
    conn.execute(
        "UPDATE sync_runs SET finished_at=?, status=?, added=?, modified=?, removed=?, error=? WHERE id=?",
        (datetime.utcnow().isoformat(timespec="seconds"), rep.status, rep.added, rep.modified, rep.removed,
         rep.error, run_id))
    conn.commit()
    return rep, touched


def write_result(conn: sqlite3.Connection, c, res: SyncResult,
                 flips: dict[str, int]) -> tuple[list[str], int, int, int]:
    """Idempotent upsert of a provider result. Returns (touched ids, added, modified, removed)."""
    p = c["provider"]
    aid = lambda provider_acct: f"{p}:{provider_acct}"  # noqa: E731
    today = date.today().isoformat()
    from .providers.plaid import is_taxable

    for a in res.accounts:
        conn.execute(
            """INSERT INTO accounts(id, connection_id, institution_name, name, official_name, type, subtype,
                                    mask, currency, is_taxable, sign_flip)
               VALUES (?,?,?,?,?,?,?,?,?,?,?)
               ON CONFLICT(id) DO UPDATE SET name=excluded.name, official_name=excluded.official_name,
                 type=excluded.type, subtype=excluded.subtype, mask=excluded.mask,
                 is_taxable=COALESCE(accounts.is_taxable, excluded.is_taxable),
                 sign_flip=excluded.sign_flip, is_active=1, updated_at=datetime('now')""",
            (aid(a.provider_id), c["id"], c["institution_name"], a.name, a.official_name, a.type, a.subtype,
             a.mask, a.currency, is_taxable(a.subtype) if a.type == "investment" else None,
             flips.get(a.provider_id, 0)))
        if a.current is not None or a.available is not None:
            conn.execute(
                """INSERT INTO balance_snapshots(account_id, snapshot_date, current, available, credit_limit)
                   VALUES (?,?,?,?,?)
                   ON CONFLICT(account_id, snapshot_date) DO UPDATE SET current=excluded.current,
                     available=excluded.available, credit_limit=excluded.credit_limit, source='provider'""",
                (aid(a.provider_id), today, a.current, a.available, a.credit_limit))

    known_accounts = {aid(a.provider_id) for a in res.accounts}
    existing = {r[0] for r in conn.execute(
        "SELECT id FROM transactions WHERE id IN (%s)" % ",".join("?" * len(res.upserts)),
        [f"{p}:{t.provider_id}" for t in res.upserts]).fetchall()} if res.upserts else set()
    added = modified = 0
    touched = []
    for t in res.upserts:
        tid = f"{p}:{t.provider_id}"
        if aid(t.account_provider_id) not in known_accounts:
            continue
        touched.append(tid)
        if tid in existing:
            modified += 1
        else:
            added += 1
        conn.execute(
            """INSERT INTO transactions(id, account_id, posted_date, authorized_date, amount, currency,
                                        description, merchant_raw, provider_category, is_pending, raw_json)
               VALUES (?,?,?,?,?,?,?,?,?,?,?)
               ON CONFLICT(id) DO UPDATE SET posted_date=excluded.posted_date,
                 authorized_date=excluded.authorized_date, amount=excluded.amount,
                 description=excluded.description, merchant_raw=excluded.merchant_raw,
                 provider_category=excluded.provider_category, is_pending=excluded.is_pending,
                 raw_json=excluded.raw_json, updated_at=datetime('now')""",
            (tid, aid(t.account_provider_id), t.posted_date, t.authorized_date, round(t.amount, 2), t.currency,
             t.description, t.merchant_raw, t.provider_category, int(t.is_pending), t.raw_json))

    removed = 0
    for rid in res.removed_ids:
        removed += conn.execute("DELETE FROM transactions WHERE id=?", (f"{p}:{rid}",)).rowcount
        conn.execute("DELETE FROM category_overrides WHERE transaction_id=?", (f"{p}:{rid}",))

    seen = set(touched)
    for acct, start in res.reconcile_windows.items():
        stale = [r[0] for r in conn.execute(
            "SELECT id FROM transactions WHERE account_id=? AND is_pending=1 AND posted_date>=?",
            (aid(acct), start)) if r[0] not in seen]
        for sid in stale:
            removed += conn.execute("DELETE FROM transactions WHERE id=?", (sid,)).rowcount

    for s in res.securities:
        conn.execute(
            """INSERT INTO securities(id, ticker, name, type, close_price, close_price_as_of, is_cash_equivalent)
               VALUES (?,?,?,?,?,?,?)
               ON CONFLICT(id) DO UPDATE SET ticker=excluded.ticker, name=excluded.name, type=excluded.type,
                 close_price=excluded.close_price, close_price_as_of=excluded.close_price_as_of,
                 is_cash_equivalent=excluded.is_cash_equivalent""",
            (f"{p}:{s.provider_id}", s.ticker, s.name, s.type, s.close_price, s.close_price_as_of,
             int(s.is_cash_equivalent)))
    if res.holdings:
        accts = {aid(h.account_provider_id) for h in res.holdings}
        conn.executemany("DELETE FROM holdings_snapshots WHERE account_id=? AND snapshot_date=?",
                         [(a, today) for a in accts])
    for h in res.holdings:
        conn.execute(
            """INSERT INTO holdings_snapshots(account_id, security_id, snapshot_date, quantity, price, value, cost_basis)
               VALUES (?,?,?,?,?,?,?)""",
            (aid(h.account_provider_id), f"{p}:{h.security_provider_id}", today, h.quantity, h.price, h.value,
             h.cost_basis))
    for t in res.inv_txns:
        conn.execute(
            """INSERT INTO investment_transactions(id, account_id, security_id, date, name, type, subtype,
                                                   quantity, price, amount, fees)
               VALUES (?,?,?,?,?,?,?,?,?,?,?)
               ON CONFLICT(id) DO UPDATE SET date=excluded.date, name=excluded.name, type=excluded.type,
                 subtype=excluded.subtype, quantity=excluded.quantity, price=excluded.price,
                 amount=excluded.amount, fees=excluded.fees""",
            (f"{p}:{t.provider_id}", aid(t.account_provider_id),
             f"{p}:{t.security_provider_id}" if t.security_provider_id else None, t.date, t.name, t.type,
             t.subtype, t.quantity, t.price, t.amount, t.fees))

    return touched, added, modified, removed


def is_stale(conn: sqlite3.Connection, max_age_minutes: float) -> bool:
    age = last_sync_age_minutes(conn)
    return age is None or age > max_age_minutes

