"""MCP server: lets Claude sync, query, and act on the ledger.

Read access goes through a read-only SQLite connection whose authorizer blanks token
columns and blocks ATTACH/PRAGMA. The only writes exposed are category overrides/rules
and budgets — no tool can touch tokens, connections, or move money.
"""

from __future__ import annotations

import re
from datetime import date

from mcp.server.mcpserver import MCPServer

from . import db
from .categorize import add_rule, categorize_all, load_rules, set_override
from .config import load_settings
from .insights import generate, snapshot
from .sync import is_stale, last_sync_age_minutes, sync_all
from .views import VIEW_DOCS

INSTRUCTIONS = """Personal finance data for one person (Chase, Amex, Schwab, Fidelity, all via Plaid).
Workflow: call `sync` first (it is a no-op if data is fresh), then `get_context` for the overall picture
(plan, goals, trends, the owner's notes), then `describe_data` and `query` for detail (read-only SQLite SQL). Prefer the v_* views. Sign convention:
transactions.amount < 0 is money out; in views use `spend` (positive, refunds net out) and `income`.
Transfers/card payments are excluded from spend. Show your numbers, cite the period, and when you
build charts/dashboards, compute data via `query`. Investment observations are educational, not
personalized financial advice; flag tax implications and suggest a professional for big decisions.
When the owner states a lasting fact, decision or preference, save it with `add_note`."""

server = MCPServer(name="finance", instructions=INSTRUCTIONS)
MAX_ROWS = 2000


def _rw():
    return db.connect(load_settings().db_path)


def _ro():
    return db.connect_readonly(load_settings().db_path)


@server.tool()
def sync(force: bool = False, max_age_minutes: int = 240) -> dict:
    """Pull the latest balances/transactions/holdings from all linked banks, then re-categorize.
    Skips the network if the last sync is newer than max_age_minutes unless force=True."""
    conn = _rw()
    try:
        if not force and not is_stale(conn, max_age_minutes):
            return {"skipped": True, "minutes_since_last_sync": round(last_sync_age_minutes(conn) or 0),
                    "health": [dict(r) for r in conn.execute("SELECT * FROM v_sync_health")]}
        reports = sync_all(conn, load_settings())
        return {"skipped": False, "connections": [r.__dict__ for r in reports]}
    finally:
        conn.close()


@server.tool()
def describe_data() -> dict:
    """Describe all queryable views and tables (columns + purpose), categories and groups."""
    conn = _ro()
    try:
        out = {"views": {}, "tables": {}, "categories": {}}
        objs = conn.execute("SELECT name, type FROM sqlite_master WHERE type IN ('view','table') "
                            "AND name NOT LIKE 'sqlite_%' ORDER BY type DESC, name").fetchall()
        for o in objs:
            cols = [r["name"] for r in conn.execute(f"PRAGMA table_info('{o['name']}')")]
            if o["type"] == "view":
                out["views"][o["name"]] = {"description": VIEW_DOCS.get(o["name"], ""), "columns": cols}
            elif o["name"] not in ("meta",):
                out["tables"][o["name"]] = [c for c in cols if c != "access_token_enc"]
        for r in conn.execute("SELECT grp, group_concat(name, ', ') AS cats FROM categories GROUP BY grp"):
            out["categories"][r["grp"]] = r["cats"]
        out["data_range"] = dict(conn.execute(
            "SELECT MIN(posted_date) AS first, MAX(posted_date) AS last, COUNT(*) AS transactions FROM transactions").fetchone())
        out["today"] = date.today().isoformat()
        return out
    finally:
        conn.close()


_WRITE_RE = re.compile(r"\b(insert|update|delete|drop|alter|create|attach|detach|pragma|vacuum|reindex)\b", re.I)


@server.tool()
def query(sql: str, max_rows: int = 500) -> dict:
    """Run one read-only SQL SELECT against the ledger (SQLite dialect). Returns columns + rows."""
    stripped = sql.strip().rstrip(";")
    if ";" in stripped:
        return {"error": "Only one statement per call."}
    if not re.match(r"^\s*(select|with)\b", stripped, re.I) or _WRITE_RE.search(stripped):
        return {"error": "Only SELECT/WITH queries are allowed."}
    conn = _ro()
    try:
        cur = conn.execute(stripped)
        cols = [d[0] for d in cur.description or []]
        rows = cur.fetchmany(min(max_rows, MAX_ROWS) + 1)
        truncated = len(rows) > min(max_rows, MAX_ROWS)
        return {"columns": cols, "rows": [list(r) for r in rows[:min(max_rows, MAX_ROWS)]], "truncated": truncated}
    except Exception as e:  # noqa: BLE001
        return {"error": f"{type(e).__name__}: {e}"}
    finally:
        conn.close()


@server.tool()
def financial_snapshot() -> dict:
    """Headline numbers: net worth (+30d/365d change), cash, investments, debts, this month and last
    month cash flow, savings rate, runway, budget status, connection health."""
    conn = _ro()
    try:
        return snapshot(conn)
    finally:
        conn.close()


@server.tool()
def insights(days: int = 30) -> list[dict]:
    """Things worth pointing out: sync problems, budget overruns, category spikes, new or pricier
    subscriptions, fees, large purchases, savings-rate trend, idle cash, portfolio concentration,
    cash drag, tax-loss-harvesting candidates."""
    conn = _ro()
    try:
        return [f.as_dict() for f in generate(conn, days=days)]
    finally:
        conn.close()


@server.tool()
def categorize(category: str, transaction_ids: list[str] | None = None, merchant_regex: str | None = None,
               merchant_name: str | None = None, transfer: bool = False) -> dict:
    """Fix categories. Either override specific transaction_ids, or add a permanent rule matching
    merchant_regex (case-insensitive, against merchant + description) for this and future transactions.
    Confirm with the user before adding broad rules."""
    conn = _rw()
    try:
        settings = load_settings()
        rules = load_rules(settings.rules_file)
        if category not in rules.groups:
            return {"error": f"Unknown category. Choose from: {sorted(rules.groups)}"}
        if transaction_ids:
            for t in transaction_ids:
                set_override(conn, t, category)
        if merchant_regex:
            add_rule(settings.rules_file, merchant_regex, category, merchant_name, transfer)
            rules = load_rules(settings.rules_file)
        n = categorize_all(conn, rules)
        return {"ok": True, "recategorized": n}
    except Exception as e:  # noqa: BLE001
        return {"error": f"{type(e).__name__}: {e}"}
    finally:
        conn.close()


@server.tool()
def set_setting(key: str, value: str | None = None) -> dict:
    """Read or change a personal setting (savings target, goal sizes, allocation targets, 401(k)/IRA
    contributions so far, home valuation, mortgage terms, auto loan, card products...).
    Call with no value to list everything. Values are stored in the local db, never in git."""
    from .planning import SETTINGS
    conn = _rw()
    try:
        if value is not None:
            if key not in SETTINGS and not key.startswith("card."):
                return {"error": "Unknown setting", "settings": {k: v[1] for k, v in SETTINGS.items()}}
            db.set_setting(conn, key, value)
            if key.startswith(("home.", "mortgage.")):
                from . import property as home
                home.update(conn)
            from .dashboard import write
            write(conn, load_settings().reports_dir / "dashboard.html")
        return {"current": db.all_settings(conn), "available": {k: v[1] for k, v in SETTINGS.items()}}
    finally:
        conn.close()


@server.tool()
def get_context() -> str:
    """The household's financial brief (CONTEXT.md): situation, net worth, plan, budgets, monthly and weekly
    trends, investments, rental, taxes, known gaps, settings and the owner's notes. Read this first for any
    broad question or recommendation; use `query` for detail."""
    s = load_settings()
    p = s.context_dir / "CONTEXT.md"
    if not p.exists() or date.fromtimestamp(p.stat().st_mtime) < date.today():
        from .context import write
        conn = _rw()
        try:
            write(conn, s.context_dir)
        finally:
            conn.close()
    return p.read_text()


@server.tool()
def add_note(text: str) -> dict:
    """Save a durable fact, decision or preference the owner states (e.g. "partner pays half the rent",
    "planning to buy a house in 2028", "prefers index funds"). It is added to the brief for future sessions.
    One plain sentence; no account numbers or passwords."""
    s = load_settings()
    from .context import add_note as _add, write
    line = _add(s.context_dir, text)
    conn = _rw()
    try:
        write(conn, s.context_dir)
    finally:
        conn.close()
    return {"saved": line}


@server.tool()
def set_budget(category: str, monthly_limit: float | None, period: str = "month") -> dict:
    """Create/update a budget (monthly_limit=None removes it). period='month' for everyday spending; 'year' for
    rare, bigger spending like travel or shopping, where monthly_limit is the amount for the whole year.
    Category 'Misc' is the monthly catch-all for lifestyle spending without a budget of its own."""
    conn = _rw()
    try:
        try:
            db.set_budget(conn, category, monthly_limit, period)
        except ValueError as e:
            return {"error": str(e)}
        return {"ok": True, "monthly": [dict(r) for r in conn.execute("SELECT * FROM v_budget_status")],
                "yearly": [dict(r) for r in conn.execute("SELECT * FROM v_budget_yearly")]}
    finally:
        conn.close()


# ---- prompts (show up as slash commands in Claude Code) --------------------------------

@server.prompt()
def monthly_review() -> str:
    """Full monthly money review."""
    return ("Sync my finances, then give me a monthly review: cash flow and savings rate vs my average, "
            "category changes that matter, recurring charges (new, increased, forgotten), budget status, "
            "net worth trend, and the 3 highest-impact actions I could take. Back every claim with numbers.")


@server.prompt()
def subscription_audit() -> str:
    """Review recurring charges and subscriptions."""
    return ("Sync, then audit my recurring charges (v_recurring plus anything monthly-looking in v_merchants). "
            "Group them, show annualized cost, flag price increases, duplicates (e.g. two streaming services "
            "with overlapping content), and ones I may not use. Rank by savings if cancelled.")


@server.prompt()
def investment_review() -> str:
    """Portfolio allocation, concentration, cash drag, tax notes."""
    return ("Sync, then review my investments: allocation by asset type and account, concentration, "
            "uninvested cash, taxable vs tax-advantaged placement, unrealized gains/losses and tax-loss "
            "harvesting candidates, contribution pace (v_investment_flows), and dividends. Compare to a simple "
            "low-cost diversified benchmark. Educational analysis, not personalized advice.")


@server.prompt()
def budget_setup() -> str:
    """Propose budgets from real spending."""
    return ("Look at my last 6 full months by category (v_monthly_category). Propose realistic monthly "
            "budgets: essentials at their typical level, lifestyle categories trimmed ~10% where I'm above my "
            "own median. Show the table and ask me before calling set_budget.")


@server.prompt()
def lifestyle_check() -> str:
    """Patterns in how and when you spend."""
    return ("Analyze my spending behavior: weekday patterns, small habitual purchases (coffee, delivery, "
            "rideshare), top merchants and their annualized cost, lifestyle creep vs last year, and which card "
            "I use per category. Give me 3 concrete, non-preachy changes ranked by dollars saved per year.")


@server.prompt()
def cleanup_categories() -> str:
    """Fix uncategorized / miscategorized transactions."""
    return ("Find Uncategorized transactions and odd categorizations (group by merchant, biggest first). "
            "Propose a category and a reusable merchant regex for each group, ask me to confirm, then apply "
            "with the categorize tool.")


def main() -> None:
    server.run("stdio")


if __name__ == "__main__":
    main()
