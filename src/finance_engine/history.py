"""Reconstruct past balances for cash and card accounts from their transactions.

Banks only report today's balance, so history normally starts on the first sync. For
checking, savings and credit cards we can walk backwards exactly:

    balance(day) = balance(first reported day) - sum(posted transactions after `day`)

(signed: cards are negative). Investment accounts can't be rebuilt this way (market moves,
RSU vests, payroll 401(k) deposits never show up as transactions), so their history still
starts on the first sync and v_net_worth_daily marks earlier days is_complete = 0.
"""

from __future__ import annotations

import sqlite3
from datetime import date, timedelta


def backfill_balances(conn: sqlite3.Connection) -> int:
    """Rebuild source='backfill' daily snapshots before each account's first real one."""
    conn.execute("DELETE FROM balance_snapshots WHERE source = 'backfill'")
    rows = 0
    accounts = conn.execute("""
        SELECT a.id, a.type, b.snapshot_date AS d0, b.current AS c0
        FROM accounts a
        JOIN balance_snapshots b ON b.account_id = a.id AND b.source = 'provider'
        WHERE a.type IN ('depository', 'credit') AND b.current IS NOT NULL
          AND b.snapshot_date = (SELECT MIN(snapshot_date) FROM balance_snapshots x
                                 WHERE x.account_id = a.id AND x.source = 'provider')""").fetchall()
    for acc in accounts:
        txns = conn.execute("""SELECT posted_date, SUM(amount) FROM transactions
                               WHERE account_id = ? AND is_pending = 0 AND posted_date <= ?
                               GROUP BY posted_date ORDER BY posted_date DESC""",
                            (acc["id"], acc["d0"])).fetchall()
        if not txns:
            continue
        sign = -1 if acc["type"] == "credit" else 1            # cards report amount owed
        signed = sign * acc["c0"]
        by_day = dict((d, amt) for d, amt in txns)
        first = date.fromisoformat(txns[-1][0]) - timedelta(days=1)
        day = date.fromisoformat(acc["d0"])
        batch = []
        while day > first:
            signed -= by_day.get(day.isoformat(), 0.0)          # undo that day's activity
            day -= timedelta(days=1)
            batch.append((acc["id"], day.isoformat(), round(sign * signed, 2)))
        conn.executemany("""INSERT OR IGNORE INTO balance_snapshots(account_id, snapshot_date, current, source)
                            VALUES (?, ?, ?, 'backfill')""", batch)
        rows += len(batch)
    conn.commit()
    return rows
