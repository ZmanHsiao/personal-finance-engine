"""Deterministic categorization: overrides > YAML rules > provider map > Uncategorized,
plus merchant cleanup and transfer pairing between your own accounts."""

from __future__ import annotations

import re
import sqlite3
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path

import yaml

EXCLUDED_CATEGORIES = {"Transfer", "Credit Card Payment", "Investment Transfer", "Loan Payment"}


@dataclass
class Rule:
    pattern: re.Pattern
    category: str
    merchant: str | None = None
    transfer: bool = False
    amount_lt: float | None = None
    amount_gt: float | None = None
    account_type: str | None = None
    tags: list[str] = field(default_factory=list)

    def matches(self, text: str, amount: float, account_type: str) -> bool:
        if self.amount_lt is not None and not amount < self.amount_lt:
            return False
        if self.amount_gt is not None and not amount > self.amount_gt:
            return False
        if self.account_type and self.account_type != account_type:
            return False
        return bool(self.pattern.search(text))


@dataclass
class Scope:
    name: str
    accounts: re.Pattern | None            # everything on matching account names belongs to this scope
    match: re.Pattern | None               # or matching merchant/description text
    categories: set[str]                   # or these categories (e.g. Rental Income)

    def applies(self, account_name: str, text: str, category: str) -> bool:
        return bool((self.accounts and self.accounts.search(account_name or ""))
                    or (self.match and self.match.search(text))
                    or category in self.categories)


@dataclass
class RuleSet:
    groups: dict[str, str]                 # category -> group
    rules: list[Rule]
    provider_map: dict[str, dict[str, str]]
    scopes: list[Scope] = field(default_factory=list)

    def map_provider(self, provider: str, cat: str | None) -> str | None:
        if not cat:
            return None
        table = self.provider_map.get(provider, {})
        key = cat if provider == "plaid" else cat.lower()
        best = None
        for prefix, target in table.items():
            if key == prefix or key.startswith(prefix + "_"):
                if best is None or len(prefix) > len(best[0]):
                    best = (prefix, target)
        return best[1] if best else None


def local_rules_path(path: Path) -> Path:
    """rules.local.yaml beside rules.yaml: private rules (people's names etc.), gitignored."""
    return path.with_name(path.stem + ".local" + path.suffix)


def load_rules(path: Path) -> RuleSet:
    cfg = yaml.safe_load(path.read_text()) or {}
    groups = {c: g for g, cats in (cfg.get("categories") or {}).items() for c in cats}
    local = local_rules_path(path)
    lcfg = (yaml.safe_load(local.read_text()) or {}) if local.exists() else {}
    local_rules = lcfg.get("rules") or []
    rules = []
    for r in [*local_rules, *(cfg.get("rules") or [])]:
        if r.get("category") not in groups:
            raise ValueError(f"rules.yaml: rule {r!r} uses unknown category {r.get('category')!r}")
        rules.append(Rule(
            pattern=re.compile(r["match"], re.I), category=r["category"], merchant=r.get("merchant"),
            transfer=bool(r.get("transfer")), amount_lt=r.get("amount_lt"), amount_gt=r.get("amount_gt"),
            account_type=r.get("account_type"), tags=list(r.get("tags") or []),
        ))
    scopes = []
    for name, sc in {**(cfg.get("scopes") or {}), **(lcfg.get("scopes") or {})}.items():   # local scopes win
        scopes.append(Scope(
            name=name,
            accounts=re.compile(sc["accounts"], re.I) if sc.get("accounts") else None,
            match=re.compile(sc["match"], re.I) if sc.get("match") else None,
            categories=set(sc.get("categories") or []),
        ))
    return RuleSet(groups=groups, rules=rules, provider_map=cfg.get("provider_map") or {}, scopes=scopes)


def add_rule(path: Path, match: str, category: str, merchant: str | None = None,
             transfer: bool = False) -> None:
    """Prepend a rule (so it wins over the generic defaults), preserving file comments."""
    re.compile(match)
    rs = load_rules(path)
    if category not in rs.groups:
        raise ValueError(f"Unknown category {category!r}. Known: {sorted(rs.groups)}")
    parts = [f"match: {yaml.safe_dump(match, default_style=chr(39)).strip()}",
             f"category: {category}"]
    if merchant:
        parts.append(f"merchant: {yaml.safe_dump(merchant, default_style=chr(39)).strip()}")
    if transfer:
        parts.append("transfer: true")
    line = "  - {" + ", ".join(parts) + "}  # added via fin\n"
    text = path.read_text()
    marker = "rules:\n"
    i = text.index(marker) + len(marker)
    path.write_text(text[:i] + line + text[i:])
    load_rules(path)  # validate


# ---- merchant cleanup ------------------------------------------------------------------

_NOISE = [
    r"^(sq|tst|sp|py|pp|paypal|pos|dd|ddbr|ckcd|debit card purchase|purchase authorized on \d\d/\d\d|recurring payment)(\s*\*\s*|\s+)",
    r"\.com\b.*$",                       # NETFLIX.COM LOS GATOS CA -> NETFLIX
    r"\s+(ach|billpay|bill pay|pmt|payment|autopay|online)$",
    r"\s+#?\d{3,}.*$",                    # store numbers and everything after
    r"\s+\d{2}/\d{2}.*$",                 # dates
    r"\s+(?:[A-Z][a-z]+\s)?[A-Z]{2}$",    # trailing "City ST"
    r"\s+(com|inc|llc|co)\.?$",
    r"\*.*$",
]


def clean_merchant(merchant_raw: str | None, description: str) -> str:
    if merchant_raw and merchant_raw.strip():
        return merchant_raw.strip()
    s = description.strip()
    for pat in _NOISE:
        s2 = re.sub(pat, "", s, flags=re.I).strip()
        if len(s2) >= 3:
            s = s2
    s = re.sub(r"\s{2,}", " ", s)
    return s.title() if s.isupper() else s


# ---- apply -----------------------------------------------------------------------------

def sync_categories(conn: sqlite3.Connection, rs: RuleSet) -> None:
    conn.execute("DELETE FROM categories")
    conn.executemany("INSERT INTO categories(name, grp) VALUES (?, ?)", rs.groups.items())
    conn.execute("INSERT OR IGNORE INTO categories(name, grp) VALUES ('Uncategorized', 'Uncategorized')")


def categorize_all(conn: sqlite3.Connection, rs: RuleSet, only_ids: list[str] | None = None) -> int:
    sync_categories(conn, rs)
    overrides = dict(conn.execute("SELECT transaction_id, category FROM category_overrides").fetchall())
    sql = """SELECT t.id, t.description, t.merchant_raw, t.provider_category, t.amount, a.type AS account_type,
                    a.name AS account_name, c.provider
             FROM transactions t JOIN accounts a ON a.id = t.account_id
             JOIN connections c ON c.id = a.connection_id"""
    rows = conn.execute(sql).fetchall() if only_ids is None else [
        r for i in range(0, len(only_ids), 500)
        for r in conn.execute(sql + f" WHERE t.id IN ({','.join('?' * len(only_ids[i:i + 500]))})",
                              only_ids[i:i + 500]).fetchall()]
    updates = []
    for r in rows:
        merchant = clean_merchant(r["merchant_raw"], r["description"])
        text = f"{merchant} | {r['description']}"
        category, source, transfer, tags = None, "default", False, []
        for rule in rs.rules:
            if rule.matches(text, r["amount"], r["account_type"]):
                category, source, transfer, tags = rule.category, "rule", rule.transfer, rule.tags
                merchant = rule.merchant or merchant
                break
        if category is None:
            category = rs.map_provider(r["provider"], r["provider_category"])
            source = "provider" if category else "default"
            if category in EXCLUDED_CATEGORIES and _hidden_purchase(r):
                category, source = None, "default"   # counts as spend unless it pairs with your own account
        if r["id"] in overrides:
            category, source = overrides[r["id"]], "override"
        category = category or "Uncategorized"
        is_transfer = transfer or category in EXCLUDED_CATEGORIES or rs.groups.get(category) == "Excluded"
        scope = next((sc.name for sc in rs.scopes
                      if sc.applies(r["account_name"], f"{merchant} | {r['description']}", category)), "personal")
        updates.append((merchant, category, source, int(is_transfer), ",".join(tags), scope, r["id"]))
    conn.executemany(
        """UPDATE transactions SET merchant=?, category=?, category_source=?, is_transfer=?, tags=?, scope=?,
           updated_at=datetime('now') WHERE id=?""", updates)
    pair_transfers(conn)
    demote_bank_moves(conn)
    conn.commit()
    return len(updates)


def _hidden_purchase(r) -> bool:
    """Plaid sometimes labels card purchases and debit-card swipes as transfers, which would hide them."""
    pc = r["provider_category"] or ""
    if r["amount"] >= 0:
        return False
    return r["account_type"] == "credit" or pc == "TRANSFER_OUT_OTHER_TRANSFER_OUT"


def demote_bank_moves(conn: sqlite3.Connection, window_days: int = 6) -> int:
    """A move between two of your bank accounts isn't investing, even if a rule called it that
    (e.g. 'SCHWAB BANK TRANSFER' from checking to Schwab checking). Counting it would double-count savings."""
    cur = conn.execute(
        f"""UPDATE transactions SET category = 'Transfer', category_source = 'transfer'
            WHERE category = 'Investment Transfer' AND category_source != 'override'
              AND account_id IN (SELECT id FROM accounts WHERE type = 'depository')
              AND EXISTS (SELECT 1 FROM transactions t2 JOIN accounts a2 ON a2.id = t2.account_id
                          WHERE a2.type = 'depository' AND t2.account_id != transactions.account_id
                            AND ABS(t2.amount + transactions.amount) < 0.005
                            AND ABS(julianday(t2.posted_date) - julianday(transactions.posted_date)) <= {window_days})""")
    return cur.rowcount


def pair_transfers(conn: sqlite3.Connection, window_days: int = 4) -> int:
    """Match uncategorized out/in pairs of the same amount across two of your accounts."""
    rows = conn.execute(
        """SELECT id, account_id, posted_date, amount FROM transactions
           WHERE is_transfer = 0 AND category IN ('Uncategorized', 'P2P Payments', 'Other Income', 'Other')
             AND is_pending = 0 ORDER BY posted_date""").fetchall()
    outs = [r for r in rows if r["amount"] < 0]
    ins = [r for r in rows if r["amount"] > 0]
    used: set[str] = set()
    paired = 0
    for o in outs:
        od = date.fromisoformat(o["posted_date"])
        for i in ins:
            if i["id"] in used or i["account_id"] == o["account_id"]:
                continue
            if abs(i["amount"] + o["amount"]) > 0.005:
                continue
            if abs((date.fromisoformat(i["posted_date"]) - od).days) <= window_days:
                used |= {i["id"], o["id"]}
                conn.executemany(
                    "UPDATE transactions SET category='Transfer', category_source='transfer', is_transfer=1 WHERE id=?",
                    [(o["id"],), (i["id"],)])
                paired += 1
                break
    return paired


def set_override(conn: sqlite3.Connection, txn_id: str, category: str, note: str | None = None) -> None:
    conn.execute(
        """INSERT INTO category_overrides(transaction_id, category, note) VALUES (?, ?, ?)
           ON CONFLICT(transaction_id) DO UPDATE SET category=excluded.category, note=excluded.note""",
        (txn_id, category, note))

