"""Completeness checks: money that moved where the ledger can't follow it.

Each finding is something the numbers may be missing (unlinked cards, unexplained transfers,
uncategorized spend). Shown by `fin audit` and in CONTEXT.md so no analysis silently ignores it."""
from __future__ import annotations

import re
import sqlite3

NEAR = "ABS(julianday(t2.posted_date) - julianday(t.posted_date)) <= 6 AND ABS(t2.amount + t.amount) < 0.005"


def _stem(desc: str) -> str:
    words = re.sub(r"[^A-Za-z ]+", " ", desc or "").split()
    return " ".join(words[:3]).title() or "Unknown"


def _group(rows, title: str, why: str) -> list[dict]:
    groups: dict[str, dict] = {}
    for r in rows:
        g = groups.setdefault(_stem(r["description"]), {"items": [], "amount": 0.0})
        g["items"].append(f"{r['posted_date']} {r['account']} {r['amount']:,.2f}")
        g["amount"] += r["amount"]
    return [{"check": title, "what": k, "amount": round(v["amount"], 2), "count": len(v["items"]),
             "why": why, "items": v["items"]} for k, v in sorted(groups.items(), key=lambda kv: kv[1]["amount"])]


def run(conn: sqlite3.Connection, min_amount: float = 100) -> list[dict]:
    q = lambda where: conn.execute(f"""
        SELECT t.posted_date, t.amount, t.description, a.name AS account FROM transactions t
        JOIN accounts a ON a.id = t.account_id WHERE t.is_pending = 0 AND {where} ORDER BY t.posted_date""").fetchall()
    out = []
    # 1. a bank account pays a card that isn't linked -> that card's spending is invisible
    out += _group(q(f"""a.type = 'depository' AND t.category = 'Credit Card Payment' AND NOT EXISTS (
                        SELECT 1 FROM transactions t2 JOIN accounts a2 ON a2.id = t2.account_id
                        WHERE a2.type = 'credit' AND {NEAR})"""),
                  "Unlinked card", "Payments go to a card that isn't connected, so its purchases are missing from spending.")
    # 2. transfers that don't land in any linked account (could be spending, savings elsewhere or a gift)
    unpaired = f"""a.type = 'depository' AND t.category = 'Transfer' AND t.category_source = 'provider'
                   AND ABS(t.amount) >= {min_amount} AND NOT EXISTS (
                     SELECT 1 FROM transactions t2 WHERE t2.id != t.id AND {NEAR})"""  # same-account pass-throughs net out
    out += _group(q(unpaired + " AND t.amount < 0"), "Money out, destination unknown",
                  "Left a linked account and didn't arrive in another one. Not counted as spending or saving.")
    out += _group(q(unpaired + " AND t.amount > 0"), "Money in, source unknown",
                  "Arrived from outside the linked accounts. Not counted as income.")
    # 3. bank -> brokerage transfers with no matching brokerage record
    out += _group(q("""a.type = 'depository' AND t.category = 'Investment Transfer'
                       AND t.posted_date >= (SELECT MIN(date) FROM investment_transactions) AND NOT EXISTS (
                       SELECT 1 FROM investment_transactions it WHERE ABS(ABS(it.amount) + t.amount) < 0.01
                         AND ABS(julianday(it.date) - julianday(t.posted_date)) <= 6)"""),
                  "Investment not seen arriving", "Counted as invested, but no linked brokerage shows it arriving.")
    # 4. uncategorized spending (last 90 days)
    unc = conn.execute("""SELECT COUNT(*), COALESCE(SUM(spend), 0) FROM v_transactions
                          WHERE category = 'Uncategorized' AND spend > 0 AND date >= date('now', '-90 days')""").fetchone()
    if unc[0]:
        out.append({"check": "Uncategorized", "what": "Spending with no category (90 days)", "amount": -round(unc[1], 2),
                    "count": unc[0], "why": "Counted as spending but not in any budget category.", "items": []})
    # 5. investment accounts with a balance but no positions
    for r in conn.execute("""SELECT b.name, b.current FROM v_balances_latest b WHERE b.type = 'investment' AND b.in_net_worth = 1
                             AND COALESCE(b.current, 0) > 0
                             AND NOT EXISTS (SELECT 1 FROM holdings_snapshots h WHERE h.account_id = b.account_id)"""):
        out.append({"check": "No positions", "what": r["name"], "amount": round(r["current"], 2), "count": 0,
                    "why": "Balance is known but not the holdings, so allocation and tax-loss checks skip it.", "items": []})
    return out


def lines(findings: list[dict]) -> list[str]:
    return [f"{f['check']}: {f['what']} — {abs(f['amount']):,.0f}" + (f" over {f['count']} items" if f['count'] > 1 else "")
            + f". {f['why']}" for f in findings]
