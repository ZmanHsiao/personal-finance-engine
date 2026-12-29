"""Week-by-week record (weekly_scores) and its CSV export.

Every sync refreshes it: spending/income flows for every week are recomputed from transactions
(so late-posting charges land in the right week), the current week's balances are taken from
today's balances, and older weeks without balances are filled from daily snapshots where those
exist. Exported as data/context/csv/weekly.csv (context.py).
"""

from __future__ import annotations

import sqlite3
from datetime import date, timedelta

from .planning import net_worth_parts

COLUMNS = ["week_start", "net_worth", "reachable", "retirement", "home_equity", "net_cash",
           "income", "spend", "rental_net", "invested"]
WEEK = "date(date, 'weekday 0', '-6 days')"         # Monday of the transaction's week


def week_start(d: date) -> str:
    return (d - timedelta(days=d.weekday())).isoformat()


def record(conn: sqlite3.Connection, today: date | None = None) -> int:
    today = today or date.today()
    conn.execute(f"""
        INSERT INTO weekly_scores(week_start, income, spend, rental_net, invested, updated_at)
        SELECT {WEEK} AS wk,
               ROUND(SUM(CASE WHEN scope = 'personal' THEN income ELSE 0 END), 2),
               ROUND(SUM(CASE WHEN scope = 'personal' THEN spend ELSE 0 END), 2),
               ROUND(SUM(CASE WHEN scope = 'rental' THEN income - spend ELSE 0 END), 2),
               ROUND(-SUM(CASE WHEN category = 'Investment Transfer' AND account_type = 'depository'
                               THEN amount ELSE 0 END), 2),
               datetime('now')
        FROM v_transactions WHERE date <= ? GROUP BY wk
        ON CONFLICT(week_start) DO UPDATE SET income = excluded.income, spend = excluded.spend,
            rental_net = excluded.rental_net, invested = excluded.invested""", (today.isoformat(),))
    nw = net_worth_parts(conn)
    cur = week_start(today)
    conn.execute("INSERT OR IGNORE INTO weekly_scores(week_start) VALUES (?)", (cur,))
    conn.execute("""UPDATE weekly_scores SET net_worth=?, reachable=?, retirement=?, home_equity=?, net_cash=?,
                    updated_at=datetime('now') WHERE week_start=?""",
                 (nw["net_worth"], nw["reachable"], nw["retirement"], nw["home_equity"], nw["cash"], cur))
    # older weeks: last available daily figure in that week
    conn.execute("""
        UPDATE weekly_scores SET
          net_worth = COALESCE(net_worth, (SELECT net_worth FROM v_net_worth_daily d WHERE is_complete = 1
                        AND d.date BETWEEN week_start AND date(week_start, '+6 days') ORDER BY d.date DESC LIMIT 1)),
          net_cash = COALESCE(net_cash, (SELECT ROUND(cash - card_debt, 2) FROM v_net_worth_daily d
                        WHERE d.date BETWEEN week_start AND date(week_start, '+6 days') ORDER BY d.date DESC LIMIT 1))
        WHERE week_start < ?""", (cur,))
    conn.commit()
    return conn.execute("SELECT COUNT(*) FROM weekly_scores").fetchone()[0]


def rows(conn: sqlite3.Connection, limit: int | None = None) -> list[dict]:
    sql = f"SELECT {', '.join(COLUMNS)} FROM weekly_scores ORDER BY week_start DESC"
    out = [dict(r) for r in conn.execute(sql + (f" LIMIT {int(limit)}" if limit else ""))]
    return out[::-1]
