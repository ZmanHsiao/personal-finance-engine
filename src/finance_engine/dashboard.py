"""Static, self-contained money dashboard: data/reports/dashboard.html, plus two pages next to it:
this month vs the targets (month.html) and the rental business review (rental.html).

Everything (data + JS + CSS) is inlined, so the file works offline and never sends your data
anywhere. Regenerated after every sync; run `uv run fin dashboard --open` to view.
Templates are dashboard.html, month.html and rental.html next to this file, sharing dashboard_base.css/.js;
numbers come from planning.py and the views.
"""

from __future__ import annotations

import json
import sqlite3
from datetime import date
from pathlib import Path

from . import planning, weekly
from .insights import generate, snapshot

HERE = Path(__file__).parent
TEMPLATE_FILE = HERE / "dashboard.html"
RENTAL_TEMPLATE = HERE / "rental.html"
MONTH_TEMPLATE = HERE / "month.html"

# Findings already shown in a dedicated section are left out of "Worth a look".
SHOWN_ELSEWHERE = {"large_transaction", "budget", "price_increase", "subscriptions_total", "tax_loss_harvest",
                   "runway", "idle_cash", "concentration", "savings_rate", "cash_drag"}


def _rows(conn, sql, *a):
    return [dict(r) for r in conn.execute(sql, a).fetchall()]


def _benchmarks(conn) -> dict:
    """S&P 500 comparisons; empty if the index hasn't been downloaded yet."""
    from . import market
    try:
        return {"bench": market.holdings_vs_sp(conn), "prop_bench": market.property_vs_sp(conn),
                "inv_bench": market.investments_vs_sp(conn)}
    except Exception:  # noqa: BLE001
        return {"bench": None, "prop_bench": None, "inv_bench": None}


def collect(conn: sqlite3.Connection) -> dict:
    cur = date.today().strftime("%Y-%m")
    saver = planning.savings_tracker(conn)
    flow = planning.money_flow(conn)
    inv = planning.investable(conn)
    return {
        "generated": date.today().isoformat(),
        "demo": bool(conn.execute("SELECT 1 FROM connections WHERE provider = 'demo' LIMIT 1").fetchone()),
        "snapshot": snapshot(conn),
        "nw": planning.net_worth_parts(conn),
        # overview
        "goals": planning.goals(conn),
        "net_worth": _rows(conn, """SELECT date, net_worth, cash, investments, other_assets, liabilities
                                    FROM v_net_worth_daily WHERE is_complete = 1"""),
        "cash_history": _rows(conn, """SELECT date, ROUND(cash - card_debt, 2) AS net_cash FROM v_net_worth_daily
                                       WHERE strftime('%w', date) = '0' OR date = (SELECT MAX(date) FROM v_net_worth_daily)"""),
        "invested_history": _rows(conn, """SELECT date, ROUND(SUM(-amount) OVER (ORDER BY date), 2) AS total
                                           FROM (SELECT date, SUM(amount) AS amount FROM v_transactions
                                                 WHERE category = 'Investment Transfer' AND account_type = 'depository'
                                                 GROUP BY date)"""),
        "weeks": weekly.rows(conn, 8),
        "projection": {"start": inv["total"], "monthly_saving": saver["avg_12m"],
                       "annual_spend": planning.personal_annual_spend(conn)},
        # this month
        "saver": saver,
        "flow": flow,
        "month_check": planning.month_check(conn, flow, saver),
        "budgets": _rows(conn, """SELECT category, monthly_limit, spent, remaining, pct_used,
                                         pct_of_month_elapsed, projected_month_end, status
                                  FROM v_budget_status ORDER BY monthly_limit DESC"""),
        "budgets_yearly": _rows(conn, "SELECT * FROM v_budget_yearly ORDER BY yearly_limit DESC"),
        "insights": [f.as_dict() for f in generate(conn, days=date.today().day) if f.kind not in SHOWN_ELSEWHERE][:8],
        "bills": planning.bills(conn),
        "txns": _rows(conn, """SELECT date, COALESCE(merchant, description) AS merchant, category, scope, spend, is_pending
                               FROM v_transactions WHERE month = ? AND spend != 0
                               ORDER BY date DESC, spend DESC""", cur),
        # spending (personal)
        "cashflow": _rows(conn, """SELECT month, personal_income AS income, personal_spend AS spend,
                                          ROUND(personal_income - personal_spend, 2) AS net,
                                          CASE WHEN personal_income > 0
                                               THEN ROUND((personal_income - personal_spend) / personal_income, 3) END
                                            AS savings_rate
                                   FROM v_monthly_cashflow ORDER BY month DESC LIMIT 13""")[::-1],
        "income_sources": _rows(conn, """SELECT category, ROUND(SUM(income), 2) AS total FROM v_transactions
                                         WHERE income > 0 AND scope = 'personal' AND date >= date('now','localtime','-365 day')
                                         GROUP BY category ORDER BY total DESC"""),
        "monthly_categories": _rows(conn, """SELECT month, category, spend FROM v_monthly_category
                                             WHERE month >= strftime('%Y-%m', 'now', 'localtime', 'start of month', '-12 month')
                                               AND category_group IN ('Essential','Lifestyle','Financial','Uncategorized')"""),
        "yoy": planning.year_over_year(conn),
        "cards": planning.cards(conn),
        # rental, investments, taxes
        "rental": (rental := planning.rental(conn)),
        "rental_biz": planning.rental_business(conn, rental),
        "has_rental": bool(conn.execute("SELECT 1 FROM transactions WHERE scope = 'rental' LIMIT 1").fetchone()),
        "allocation": planning.allocation(conn),
        "growth": planning.growth(conn),
        **_benchmarks(conn),
        "holdings": _rows(conn, """SELECT ticker, security_name, SUM(value) AS value, SUM(cost_basis) AS cost,
                                          SUM(unrealized_gain) AS gain
                                   FROM v_holdings_latest WHERE value > 0 AND is_cash_equivalent = 0
                                   GROUP BY ticker, security_name ORDER BY value DESC LIMIT 15"""),
        "taxes": planning.taxes(conn),
        "accounts": _rows(conn, """SELECT institution, name, type, subtype, mask, signed_balance, in_net_worth, source
                                   FROM v_balances_latest WHERE ABS(signed_balance) >= 1
                                   ORDER BY CASE type WHEN 'depository' THEN 1 WHEN 'credit' THEN 2
                                            WHEN 'investment' THEN 3 ELSE 4 END, ABS(signed_balance) DESC"""),
        "partner_share": planning.setting(conn, "partner.rent_share") or 0,
        "month": cur,
    }


def render(data: dict, template: Path = TEMPLATE_FILE) -> str:
    payload = json.dumps(data, default=str).replace("</", "<\\/")
    return (template.read_text()
            .replace("/*__BASE_CSS__*/", (HERE / "dashboard_base.css").read_text())
            .replace("//__BASE_JS__", (HERE / "dashboard_base.js").read_text())
            .replace("__DATA__", payload))


def rental_data(data: dict) -> dict:
    """The rental review page's data: the business on its own, none of the personal numbers."""
    return {"generated": data["generated"], "demo": data["demo"], **data["rental_biz"]}


MONTH_KEYS = ("generated", "demo", "month", "has_rental", "month_check", "saver", "flow", "budgets", "budgets_yearly", "insights", "bills", "txns")
MOVED_TO_MONTH = ("month_check", "flow", "budgets", "budgets_yearly", "insights", "bills", "txns")


def write(conn: sqlite3.Connection, out: Path) -> Path:
    """Write the dashboard to `out`, and month.html and rental.html beside it."""
    out.parent.mkdir(parents=True, exist_ok=True)
    data = collect(conn)
    pages = {out: render({k: v for k, v in data.items() if k not in MOVED_TO_MONTH}),
             out.with_name("month.html"): render({k: data[k] for k in MONTH_KEYS}, MONTH_TEMPLATE),
             out.with_name("rental.html"): render(rental_data(data), RENTAL_TEMPLATE)}
    for f, html in pages.items():
        f.write_text(html)
        f.chmod(0o600)
    return out
