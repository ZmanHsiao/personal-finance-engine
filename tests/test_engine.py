"""Offline tests: fake Plaid/Teller APIs via httpx.MockTransport. No credentials needed."""

from __future__ import annotations

import json
from datetime import date, timedelta

import httpx
import pytest

from finance_engine import crypto, db
from finance_engine.categorize import add_rule, categorize_all, clean_merchant, load_rules, sync_categories
from finance_engine.config import PROJECT_ROOT, load_settings
from finance_engine.providers import plaid as plaid_p
from finance_engine.providers import teller as teller_p
from finance_engine.providers.base import ReauthRequired
from finance_engine.sync import add_connection, write_result

TODAY = date.today()
D = lambda n: (TODAY - timedelta(days=n)).isoformat()  # noqa: E731


@pytest.fixture
def env(tmp_path, monkeypatch):
    rules = tmp_path / "rules.yaml"
    rules.write_text((PROJECT_ROOT / "rules.yaml").read_text())
    (tmp_path / "rules.local.yaml").write_text(                   # a rental scope, as a renter-landlord sets it up
        "scopes:\n  rental:\n    accounts: 'business'\n    match: 'mtge pay|\\bmortgage\\b|turno|housekeeping'\n"
        "    categories: [Rental Income]\n")
    monkeypatch.setenv("FIN_DB", str(tmp_path / "t.db"))
    monkeypatch.setenv("FIN_KEY_FILE", str(tmp_path / "k.key"))
    monkeypatch.setenv("FIN_RULES", str(rules))
    s = load_settings()
    crypto.create_key(s.key_file)
    conn = db.connect(s.db_path)
    yield s, conn
    conn.close()


# ---- Plaid --------------------------------------------------------------------------------

def plaid_txn(tid, amount, pending=False, name="STARBUCKS 123", days=2):
    return {"transaction_id": tid, "account_id": "acc1", "amount": amount, "date": D(days),
            "name": name, "merchant_name": None, "pending": pending, "iso_currency_code": "USD",
            "personal_finance_category": {"primary": "FOOD_AND_DRINK", "detailed": "FOOD_AND_DRINK_COFFEE"}}


class FakePlaid:
    def __init__(self, pages):
        self.pages = pages  # cursor -> response
        self.calls = []

    def __call__(self, request: httpx.Request):
        body = json.loads(request.content)
        self.calls.append((request.url.path, body))
        if request.url.path == "/accounts/get":
            return httpx.Response(200, json={"accounts": [{"account_id": "acc1", "name": "Checking", "type": "depository",
                                                           "subtype": "checking", "mask": "0001",
                                                           "balances": {"current": 1000, "available": 900}}],
                                             "item": {"products": ["transactions"]}})
        if request.url.path == "/transactions/sync":
            return httpx.Response(200, json=self.pages[body.get("cursor")])
        return httpx.Response(400, json={"error_code": "INVALID_PRODUCT", "error_message": "nope"})


def run_plaid(s, conn, fake, cid):
    client = plaid_p.PlaidClient("id", "secret", "sandbox", transport=httpx.MockTransport(fake))
    row = conn.execute("SELECT * FROM connections WHERE id=?", (cid,)).fetchone()
    res = plaid_p.fetch(client, "tok", cursor=row["cursor"], products={"transactions"}, initial=False)
    write_result(conn, row, res, {})
    conn.execute("UPDATE connections SET cursor=? WHERE id=?", (res.new_cursor, cid))
    conn.commit()
    return res


def test_plaid_pending_to_posted_and_removed(env):
    s, conn = env
    cid = add_connection(conn, s, provider="plaid", institution="Bank", item_id="item1",
                         access_token="tok", products=["transactions"])
    fake = FakePlaid({
        None: {"added": [plaid_txn("p1", 5.25, pending=True), plaid_txn("x1", 40.0, name="DOORDASH")],
               "modified": [], "removed": [], "next_cursor": "c1", "has_more": True},
        "c1": {"added": [plaid_txn("pay", -2000.0, name="ACME PAYROLL DIR DEP", days=5)],
               "modified": [], "removed": [], "next_cursor": "c2", "has_more": False},
    })
    run_plaid(s, conn, fake, cid)
    rows = {r["id"]: r for r in conn.execute("SELECT * FROM transactions")}
    assert set(rows) == {"plaid:p1", "plaid:x1", "plaid:pay"}
    assert rows["plaid:p1"]["amount"] == -5.25 and rows["plaid:p1"]["is_pending"] == 1
    assert rows["plaid:pay"]["amount"] == 2000.0

    # Next sync: pending p1 posts as new id p2 (Plaid removes p1), x1 gets modified.
    fake.pages["c2"] = {"added": [plaid_txn("p2", 5.75)], "modified": [plaid_txn("x1", 42.0, name="DOORDASH")],
                        "removed": [{"transaction_id": "p1"}], "next_cursor": "c3", "has_more": False}
    run_plaid(s, conn, fake, cid)
    rows = {r["id"]: r for r in conn.execute("SELECT * FROM transactions")}
    assert set(rows) == {"plaid:p2", "plaid:x1", "plaid:pay"}
    assert rows["plaid:x1"]["amount"] == -42.0
    assert conn.execute("SELECT COUNT(*) FROM balance_snapshots").fetchone()[0] == 1

    # Re-running the same cursor is idempotent.
    fake.pages["c3"] = {"added": [], "modified": [], "removed": [], "next_cursor": "c3", "has_more": False}
    run_plaid(s, conn, fake, cid)
    assert conn.execute("SELECT COUNT(*) FROM transactions").fetchone()[0] == 3


def test_plaid_mutation_during_pagination_restarts(env):
    s, conn = env
    calls = {"n": 0}

    def handler(req):
        body = json.loads(req.content)
        if req.url.path == "/transactions/sync":
            calls["n"] += 1
            if body.get("cursor") == "mid" and calls["n"] == 2:
                return httpx.Response(400, json={"error_code": "TRANSACTIONS_SYNC_MUTATION_DURING_PAGINATION"})
            if body.get("cursor") is None:
                return httpx.Response(200, json={"added": [plaid_txn("a", 1)], "modified": [], "removed": [],
                                                 "next_cursor": "mid", "has_more": True})
            return httpx.Response(200, json={"added": [plaid_txn("b", 2)], "modified": [], "removed": [],
                                             "next_cursor": "end", "has_more": False})
        return FakePlaid({})(req)

    client = plaid_p.PlaidClient("id", "s", "sandbox", transport=httpx.MockTransport(handler))
    res = plaid_p.fetch(client, "tok", cursor=None, products={"transactions"}, initial=True)
    assert [t.provider_id for t in res.upserts] == ["a", "b"]   # no duplicates from the aborted pass
    assert res.new_cursor == "end"


def test_plaid_login_required_raises_reauth():
    def handler(req):
        return httpx.Response(400, json={"error_code": "ITEM_LOGIN_REQUIRED", "error_message": "login"})
    client = plaid_p.PlaidClient("id", "s", "sandbox", transport=httpx.MockTransport(handler))
    with pytest.raises(ReauthRequired):
        plaid_p.fetch(client, "tok", cursor=None, products={"transactions"}, initial=True)


def test_plaid_module_never_removes_items():
    src = (PROJECT_ROOT / "src/finance_engine/providers/plaid.py").read_text()
    assert "/item/remove" not in src.replace("NO /item/remove", "")


# ---- Teller -------------------------------------------------------------------------------

def teller_handler(txns_by_account, accounts):
    def handler(req: httpx.Request):
        p = req.url.path
        if p == "/accounts":
            return httpx.Response(200, json=accounts)
        if p.endswith("/balances"):
            return httpx.Response(200, json={"ledger": "-350.00", "available": "4650.00"})
        if p.endswith("/transactions"):
            aid = p.split("/")[2]
            return httpx.Response(200, json=txns_by_account[aid])
        return httpx.Response(404, json={"error": {"code": "not_found"}})
    return handler


def tt(tid, amount, desc, days=1, status="posted", aid="card1"):
    return {"id": tid, "account_id": aid, "amount": amount, "date": D(days), "description": desc,
            "status": status, "details": {"category": "dining", "counterparty": {"name": None}}}


def test_teller_sign_detection_and_pending_reconcile(env):
    s, conn = env
    accounts = [{"id": "card1", "name": "Gold Card", "type": "credit", "subtype": "credit_card",
                 "last_four": "1001", "currency": "USD", "status": "open"}]
    # This card reports purchases POSITIVE and payments NEGATIVE -> must be flipped.
    data = {"card1": [tt("t1", "25.00", "GARDEN RESTAURANT", status="pending"),
                      tt("t2", "-500.00", "AUTOPAY PAYMENT - THANK YOU", days=3)]}
    cid = add_connection(conn, s, provider="teller", institution="Amex", item_id="enr1",
                         access_token="tok", products=["transactions"])
    row = conn.execute("SELECT * FROM connections WHERE id=?", (cid,)).fetchone()
    client = teller_p.TellerClient("tok", "sandbox", transport=httpx.MockTransport(teller_handler(data, accounts)))
    res, flips = teller_p.fetch(client, initial=True, sign_flips={})
    write_result(conn, row, res, flips)
    amounts = dict(conn.execute("SELECT id, amount FROM transactions").fetchall())
    assert amounts == {"teller:t1": -25.0, "teller:t2": 500.0}
    assert conn.execute("SELECT sign_flip FROM accounts").fetchone()[0] == 1
    bal = conn.execute("SELECT current, credit_limit FROM balance_snapshots").fetchone()
    assert tuple(bal) == (350.0, 5000.0)

    # Pending t1 posts under new id t3 -> t1 must disappear (no double count).
    data["card1"] = [tt("t3", "26.50", "GARDEN RESTAURANT"), tt("t2", "-500.00", "AUTOPAY PAYMENT - THANK YOU", days=3)]
    res, flips = teller_p.fetch(client, initial=False, sign_flips=flips)
    write_result(conn, row, res, flips)
    amounts = dict(conn.execute("SELECT id, amount FROM transactions").fetchall())
    assert amounts == {"teller:t3": -26.5, "teller:t2": 500.0}


def test_teller_disconnected_is_reauth():
    def handler(req):
        return httpx.Response(404, json={"error": {"code": "enrollment.disconnected.credentials_invalid",
                                                   "message": "login changed"}})
    client = teller_p.TellerClient("tok", "sandbox", transport=httpx.MockTransport(handler))
    with pytest.raises(ReauthRequired):
        teller_p.fetch(client, initial=True, sign_flips={})


# ---- categorization ------------------------------------------------------------------------

def _seed(conn, s, rows):
    cid = add_connection(conn, s, provider="teller", institution="Chase", item_id="e", access_token="t",
                         products=[])
    for aid, typ in (("teller:chk", "depository"), ("teller:card", "credit")):
        conn.execute("INSERT INTO accounts(id, connection_id, institution_name, name, type) VALUES (?,?,?,?,?)",
                     (aid, cid, "Chase", aid, typ))
    conn.executemany("INSERT INTO transactions(id, account_id, posted_date, amount, description) VALUES (?,?,?,?,?)", rows)


def test_categorize_rules_transfers_and_overrides(env):
    s, conn = env
    _seed(conn, s, [
        ("teller:1", "teller:chk", D(3), -800.0, "CHASE CREDIT CRD AUTOPAY"),
        ("teller:2", "teller:card", D(2), 800.0, "AUTOPAY PAYMENT - THANK YOU"),
        ("teller:3", "teller:card", D(5), -6.1, "SQ *ESPRESSO BAR"),
        ("teller:4", "teller:chk", D(1), 3000.0, "ACME PAYROLL DIR DEP"),
        ("teller:5", "teller:chk", D(4), -250.0, "SOMETHING ODD"),
        ("teller:6", "teller:card", D(3), 250.0, "MYSTERY CREDIT"),
        ("teller:7", "teller:card", D(6), -42.0, "PSE AUTOPAY"),
    ])
    categorize_all(conn, load_rules(s.rules_file))
    cat = {r["id"]: (r["category"], r["is_transfer"]) for r in conn.execute("SELECT * FROM transactions")}
    assert cat["teller:1"] == ("Credit Card Payment", 1)
    assert cat["teller:2"] == ("Credit Card Payment", 1)
    assert cat["teller:3"] == ("Coffee", 0)
    assert cat["teller:4"] == ("Paycheck", 0)
    assert cat["teller:5"] == ("Transfer", 1) and cat["teller:6"] == ("Transfer", 1)   # paired
    assert cat["teller:7"][1] == 0          # a utility autopay is NOT a card payment
    spend = conn.execute("SELECT SUM(spend), SUM(income) FROM v_transactions").fetchone()
    assert spend[0] == pytest.approx(6.1 + 42.0) and spend[1] == 3000.0

    add_rule(s.rules_file, r"pse autopay", "Utilities", "City Energy")
    from finance_engine.categorize import set_override
    set_override(conn, "teller:3", "Dining")
    categorize_all(conn, load_rules(s.rules_file))
    r7 = conn.execute("SELECT merchant, category FROM transactions WHERE id='teller:7'").fetchone()
    assert tuple(r7) == ("City Energy", "Utilities")
    assert conn.execute("SELECT category FROM transactions WHERE id='teller:3'").fetchone()[0] == "Dining"


@pytest.mark.parametrize("raw,expected", [
    ("SQ *ESPRESSO BAR", "Espresso Bar"),
    ("SPOTIFY USA", "Spotify Usa"),
    ("NETFLIX.COM LOS GATOS CA", "Netflix"),
    ("TST* TONY'S TOMATO PIE", "Tony'S Tomato Pie"),
    ("STARBUCKS STORE 12345", "Starbucks Store"),
])
def test_clean_merchant(raw, expected):
    assert clean_merchant(None, raw) == expected


# ---- agent safety -------------------------------------------------------------------------

def test_readonly_connection_hides_tokens_and_blocks_writes(env):
    s, conn = env
    add_connection(conn, s, provider="plaid", institution="X", item_id="i", access_token="SECRET", products=[])
    ro = db.connect_readonly(s.db_path)
    assert ro.execute("SELECT access_token_enc FROM connections").fetchone()[0] is None
    with pytest.raises(Exception):
        ro.execute("DELETE FROM connections")
    with pytest.raises(Exception):
        ro.execute("ATTACH DATABASE ':memory:' AS x")
    # Token is still decryptable through the normal path.
    from finance_engine.sync import access_token
    assert access_token(conn, s, 1) == "SECRET"


def test_demo_dataset_end_to_end(env):
    s, conn = env
    from finance_engine.demo import build
    from finance_engine.insights import generate, snapshot
    build(conn, s, months=14)
    snap = snapshot(conn)
    assert snap["net_worth"] and snap["net_worth"] > 0
    kinds = {f.kind for f in generate(conn)}
    assert {"new_recurring", "tax_loss_harvest", "fees"} <= kinds
    assert conn.execute("SELECT COUNT(*) FROM v_recurring WHERE merchant='Netflix' AND price_changed_on IS NOT NULL").fetchone()[0] == 1
    unc = conn.execute("SELECT COUNT(*) FROM transactions WHERE category='Uncategorized'").fetchone()[0]
    assert unc == 0


def test_plaid_update_mode_requests_additional_consent():
    seen = {}

    def handler(req):
        seen.update(json.loads(req.content))
        return httpx.Response(200, json={"link_token": "link-x"})
    client = plaid_p.PlaidClient("id", "s", "sandbox", transport=httpx.MockTransport(handler))
    client.link_token(products=["transactions"], access_token="tok", add_products=["investments"])
    assert seen["access_token"] == "tok" and seen["additional_consented_products"] == ["investments"]
    assert "products" not in seen          # update mode must never create a new Item


def test_dashboard_renders_from_demo(env, tmp_path):
    s, conn = env
    from finance_engine.dashboard import write
    from finance_engine.demo import build
    build(conn, s, months=14)
    html = write(conn, tmp_path / "dash.html").read_text()
    assert "Money dashboard" in html and "__DATA__" not in html
    assert "Hide numbers" in html
    assert '"net_worth"' in html and "</script>" in html
    assert "__BASE_" not in html and "function lineChart" in html
    rental_html = (tmp_path / "rental.html").read_text()
    assert "Rental business review" in rental_html and "__DATA__" not in rental_html and "__BASE_" not in rental_html
    assert '"net_worth"' not in rental_html and '"holdings"' not in rental_html     # business only, nothing personal
    month_html = (tmp_path / "month.html").read_text()
    assert "This month" in month_html and "__DATA__" not in month_html and '"month_check"' in month_html
    assert '"month_check"' not in html and '"holdings"' not in month_html            # each page carries only its own data
    from finance_engine.dashboard import collect
    d = collect(conn)
    assert d["projection"]["start"] > 0 and d["projection"]["annual_spend"] > 0
    assert d["monthly_categories"] and d["saver"]["months"] and d["month_check"]["score"] and d["month_check"]["lines"]
    P = d["month_check"]["plan"]
    assert P["spare"] == pytest.approx(P["saves"] - P["target"]) and P["saves"] == pytest.approx(P["profit"] + P["budgeted_actual"] - P["monthly"] - P["yearly"] / 12, abs=0.05)
    assert d["goals"] and d["allocation"]["rows"] and d["rental"] is not None and d["cards"]["rows"]
    assert d["rental_biz"]["months"] == []          # demo has no rental: the review page shows its empty state
    assert abs(d["nw"]["net_worth"] - (d["nw"]["cash"] + d["nw"]["investments"] + d["nw"]["home_equity"])) < 1
    nw = d["nw"]   # the balance sheet and the three "how reachable" tiles must both add up to net worth
    assert abs(nw["own"] - nw["owe"] - nw["net_worth"]) < 1
    assert abs(nw["reachable"] + nw["retirement"] + nw["home_equity"] - nw["net_worth"]) < 1
    assert abs(sum(g["value"] for g in nw["assets"]) - nw["own"]) < 1


def test_mortgage_schedule_and_home_estimate(env):
    from finance_engine import property as home
    s, conn = env
    for k, v in {"mortgage.principal": 500000, "mortgage.rate": 6, "mortgage.first_payment": "2025-05",
                 "home.zip": "00001", "home.anchor_value": 1000000, "home.anchor_month": "2025-03"}.items():
        db.set_setting(conn, k, v)
    t = home.loan_terms(conn)
    assert t["payment"] == pytest.approx(2997.75, abs=0.01)
    sched = home.schedule(t)
    assert len(sched) == 360 and sched[-1].balance == pytest.approx(0, abs=1)
    assert sched[0].interest == pytest.approx(500000 * 0.06 / 12, abs=0.01)
    csv_text = ("RegionID,SizeRank,RegionName,RegionType,StateName,State,City,Metro,CountyName,2025-02-28,2025-03-31,2025-04-30\n"
                '1,1,10001,zip,NY,NY,New York,"New York, NY",X,1,1,1\n'
                '2,2,00001,zip,XX,XX,Town,"Metro, XX",County,990000,1000000,980000\n')
    fake = httpx.MockTransport(lambda req: httpx.Response(200, text=csv_text))
    assert home.refresh_index(conn, "00001", transport=fake) == 3
    assert home.home_values(conn) == [("2025-03", 1000000.0), ("2025-04", 980000.0)]
    out = home.update(conn, fetch=False)
    assert out["home"] == ("2025-04", 980000.0) and out["mortgage"] < 500000
    nw = conn.execute("SELECT other_assets, liabilities FROM v_net_worth_daily ORDER BY date DESC LIMIT 1").fetchone()
    assert nw["other_assets"] == 980000.0 and nw["liabilities"] == pytest.approx(out["mortgage"])
    assert conn.execute("SELECT COUNT(*) FROM v_sync_health").fetchone()[0] == 0     # estimates aren't a bank


def test_unvested_rsu_not_in_net_worth(env):
    from finance_engine.sync import apply_account_rules
    s, conn = env
    cid = add_connection(conn, s, provider="plaid", institution="Fidelity", item_id="i5", access_token="t", products=[])
    for aid, name in (("plaid:rsu", "EMPLOYER RSU"), ("plaid:brk", "Individual")):
        conn.execute("INSERT INTO accounts(id, connection_id, institution_name, name, type) VALUES (?,?,?,?,?)",
                     (aid, cid, "Fidelity", name, "investment"))
        conn.execute("INSERT INTO balance_snapshots(account_id, snapshot_date, current) VALUES (?,?,?)",
                     (aid, date.today().isoformat(), 1000.0))
    apply_account_rules(conn)
    assert conn.execute("SELECT net_worth FROM v_net_worth_daily").fetchone()[0] == 1000.0
    db.set_setting(conn, "rsu.unvested_match", "^$")          # e.g. once everything has vested
    apply_account_rules(conn)
    assert conn.execute("SELECT net_worth FROM v_net_worth_daily").fetchone()[0] == 2000.0


def test_settings_roundtrip_and_alerts(env):
    from finance_engine.alerts import pending
    s, conn = env
    db.set_setting(conn, "savings.monthly_target", 5000)
    assert db.get_setting(conn, "savings.monthly_target") == 5000.0
    db.set_setting(conn, "savings.monthly_target", None)
    assert db.get_setting(conn, "savings.monthly_target", "x") == "x"
    sync_categories(conn, load_rules(s.rules_file))
    db.set_budget(conn, "Dining", 10)
    cid = add_connection(conn, s, provider="plaid", institution="Chase", item_id="i4", access_token="t", products=[])
    conn.execute("INSERT INTO accounts(id, connection_id, institution_name, name, type) VALUES (?,?,?,?,?)",
                 ("plaid:card", cid, "Chase", "Card", "credit"))
    conn.execute("INSERT INTO transactions(id, account_id, posted_date, amount, description) VALUES (?,?,?,?,?)",
                 ("plaid:d1", "plaid:card", date.today().isoformat(), -50.0, "GARDEN RESTAURANT"))
    categorize_all(conn, load_rules(s.rules_file))
    keys = [k for k, _, _ in pending(conn)]
    assert any(k.startswith("budget:") and k.endswith(":Dining:over") for k in keys)
    conn.execute("INSERT INTO meta(key, value) VALUES (?, 'x')", (f"alert:{keys[0]}",))
    assert keys[0] not in [k for k, _, _ in pending(conn)]          # each alert fires once


def test_rental_scope_splits_books(env):
    s, conn = env
    cid = add_connection(conn, s, provider="plaid", institution="Amex", item_id="i9", access_token="t", products=[])
    for aid, name, typ in (("plaid:chk", "TOTAL CHECKING", "depository"), ("plaid:biz", "Blue Business Plus Card", "credit"),
                           ("plaid:card", "Gold Card", "credit")):
        conn.execute("INSERT INTO accounts(id, connection_id, institution_name, name, type) VALUES (?,?,?,?,?)",
                     (aid, cid, "X", name, typ))
    conn.executemany("INSERT INTO transactions(id, account_id, posted_date, amount, description) VALUES (?,?,?,?,?)", [
        ("plaid:r1", "plaid:chk", D(5), 3000.0, "AIRBNB PAYMENTS ABC PPD"),
        ("plaid:r2", "plaid:chk", D(4), -5600.0, "LENDER PMT MTGE PAYMT"),
        ("plaid:r3", "plaid:biz", D(3), -300.0, "WAYFAIR"),
        ("plaid:p1", "plaid:card", D(2), -50.0, "GARDEN RESTAURANT"),
        ("plaid:p2", "plaid:card", D(2), -400.0, "AIRBNB * HMXYZ"),        # personal travel booking
    ])
    categorize_all(conn, load_rules(s.rules_file))
    scope = dict(conn.execute("SELECT id, scope FROM transactions").fetchall())
    assert scope == {"plaid:r1": "rental", "plaid:r2": "rental", "plaid:r3": "rental",
                     "plaid:p1": "personal", "plaid:p2": "personal"}
    tot = conn.execute("""SELECT SUM(revenue), SUM(operating_expenses), SUM(mortgage), SUM(cash_flow)
                          FROM v_rental_monthly""").fetchone()
    assert tuple(tot) == (3000.0, 300.0, 5600.0, -2900.0)
    personal = conn.execute("SELECT SUM(spend) FROM v_monthly_category").fetchone()[0]
    assert personal == pytest.approx(450.0)


def test_rental_business_review(env, tmp_path):
    s, conn = env
    from finance_engine import planning
    from finance_engine.dashboard import write
    cid = add_connection(conn, s, provider="plaid", institution="Amex", item_id="i10", access_token="t", products=[])
    for aid, name, typ in (("plaid:chk", "TOTAL CHECKING", "depository"), ("plaid:biz", "Blue Business Plus Card", "credit")):
        conn.execute("INSERT INTO accounts(id, connection_id, institution_name, name, type) VALUES (?,?,?,?,?)",
                     (aid, cid, "X", name, typ))
    first = date.today().replace(day=15)
    rows = [("plaid:pre", "plaid:biz", (first - timedelta(days=30 * 9)).isoformat(), -200.0, "WAYFAIR")]  # before opening
    for k in range(1, 8):
        d = (first - timedelta(days=30 * k)).isoformat()
        rows += [(f"plaid:a{k}", "plaid:chk", d, 1000.0 * k, "AIRBNB PAYMENTS ABC PPD"),
                 (f"plaid:v{k}", "plaid:chk", d, 500.0, "HOMEAWAY.COM VRBO PAYOUT"),
                 (f"plaid:m{k}", "plaid:chk", d, -3000.0, "LENDER PMT MTGE PAYMT"),
                 (f"plaid:c{k}", "plaid:biz", d, -100.0, "WAYFAIR")]
    conn.executemany("INSERT INTO transactions(id, account_id, posted_date, amount, description) VALUES (?,?,?,?,?)", rows)
    categorize_all(conn, load_rules(s.rules_file))
    b = planning.rental_business(conn)
    assert b["since"] == min(m["month"] for m in b["months"]) and b["preopen"]["total"] == 200.0
    assert b["months"][-1]["partial"] and b["months"][-1]["month"] == date.today().strftime("%Y-%m")
    assert b["life"]["revenue"] == pytest.approx(sum(1000.0 * k + 500 for k in range(1, 8)))
    assert b["life"]["payouts"] == 14 and b["life"]["mortgage"] == 21000.0
    for t in [*b["years"].values(), b["ttm"], b["life"]]:     # the P&L ties out every way it's cut
        assert t["noi"] == pytest.approx(t["revenue"] - t["operating"], abs=0.05)
        assert t["cash_flow"] == pytest.approx(t["noi"] - t["mortgage"], abs=0.05)
        assert t["operating"] == pytest.approx(sum(t["opex"].values()), abs=0.05)
    assert sum(t["revenue"] for t in b["years"].values()) == pytest.approx(b["life"]["revenue"])
    assert b["merchants"][0]["merchant"] and any("payout" in r["title"].lower() for r in b["review"])
    write(conn, tmp_path / "dashboard.html")
    page = (tmp_path / "rental.html").read_text()
    assert '"since"' in page and '"net_worth"' not in page


def test_stays_import_metrics_and_payout_matching(env, tmp_path):
    s, conn = env
    from finance_engine import stays
    cid = add_connection(conn, s, provider="plaid", institution="Chase", item_id="i11", access_token="t", products=[])
    conn.execute("INSERT INTO accounts(id, connection_id, institution_name, name, type) VALUES ('plaid:chk', ?, 'X', 'TOTAL CHECKING', 'depository')", (cid,))
    today = date(2026, 6, 15)
    csv_text = ("Listing,Platform,Guest,Status,Booked on,Check-in,Check-out,Payout (net $),Refunded?,Party size,Pets,Purpose,Their review of us (★)\n"
                "House,Airbnb,Zed,Complete,2026-03-01,2026-04-01,2026-04-05,800.00,FALSE,4,0,Tourism,5\n"     # exact payout
                "House,VRBO,Bo,Complete,2026-03-10,2026-04-10,2026-04-12,600.00,FALSE,2,0,Event,\n"            # paid in two deposits
                "House,Airbnb,Cy,Cancelled,2026-03-15,2026-04-20,2026-04-25,1000.00,TRUE,6,0,Tourism,\n"       # refunded: no nights, no money
                "House,Airbnb,Di,Complete,2026-04-01,2026-05-01,2026-05-11,1500.00,FALSE,3,1,Work,4\n"         # paid 1,450: a difference
                "House,Airbnb,Ed,Upcoming,2026-05-20,2026-06-20,2026-06-23,900.00,FALSE,2,0,Tourism,\n")
    f = tmp_path / "b.csv"
    f.write_text(csv_text)
    r = stays.import_csv(conn, f)
    assert r["stays"] == 5 and r["payout"] == 3800.0
    assert conn.execute("SELECT COUNT(*) FROM rental_stays").fetchone()[0] == 5
    assert "Zed" not in str(conn.execute("SELECT * FROM rental_stays").fetchall())        # guest names are never stored
    stays.import_csv(conn, f)                                                              # re-import replaces, never duplicates
    assert conn.execute("SELECT COUNT(*) FROM rental_stays").fetchone()[0] == 5
    bad = tmp_path / "bad.csv"
    bad.write_text(csv_text.replace("2026-04-05", "2026-03-30"))
    with pytest.raises(ValueError, match="row 2"):
        stays.import_csv(conn, bad)
    assert conn.execute("SELECT COUNT(*) FROM rental_stays").fetchone()[0] == 5         # a bad file changes nothing
    m = stays.metrics(conn, "2026-04", today)
    apr, may = m["periods"]["op"], [x for x in m["months"] if x["month"] == "2026-05"][0]
    assert may["nights"] == 10 and may["available"] == 31 and may["adr"] == pytest.approx(150.0)
    april = [x for x in m["months"] if x["month"] == "2026-04"][0]
    assert april["nights"] == 6 and april["stay_revenue"] == pytest.approx(1400.0) and april["cancelled"] == 1
    assert apr["nights"] == 16 and apr["available"] == 61 and apr["cancel_lost"] == 1000.0
    assert m["use"]["2026"] == {"stays": 4, "nights": 19, "avg": 4.8, "over_7": 1}
    assert [u["check_in"] for u in m["upcoming"]] == ["2026-06-20"] and m["pace"][0]["nights"] == 3
    conn.executemany("INSERT INTO transactions(id, account_id, posted_date, amount, description) VALUES (?,?,?,?,?)", [
        ("plaid:p1", "plaid:chk", "2026-04-02", 800.0, "AIRBNB PAYMENTS X PPD"),
        ("plaid:p2", "plaid:chk", "2026-04-11", 350.0, "Homeaway.com, In Hom PPD"),
        ("plaid:p3", "plaid:chk", "2026-04-11", 250.0, "Homeaway.com, In Hom PPD"),
        ("plaid:p4", "plaid:chk", "2026-05-02", 1450.0, "AIRBNB PAYMENTS Y PPD"),
        ("plaid:p5", "plaid:chk", "2026-05-20", 75.0, "AIRBNB PAYMENTS Z PPD")])          # no stay: a resolution payment
    categorize_all(conn, load_rules(s.rules_file))
    x = stays.match_payouts(conn, today)
    assert x["exact"] == 1 and len(x["split"]) == 1 and x["diff"][0]["diff"] == -50.0
    assert x["extra"] == [{"date": "2026-05-20", "amount": 75.0, "platform": "Airbnb"}] and x["unpaid"] == []


def test_local_rules_win_and_stay_out_of_rules_yaml(env):
    s, conn = env
    s.rules_file.with_name("rules.local.yaml").write_text(
        "rules:\n  - {match: 'zelle payment (to|from) pat\\b', category: Household Share, merchant: Partner}\n")
    rs = load_rules(s.rules_file)
    assert rs.rules[0].category == "Household Share"           # local rules are checked first
    assert "pat" not in s.rules_file.read_text().lower().split("rules:")[1]
    cid = add_connection(conn, s, provider="plaid", institution="Chase", item_id="i8", access_token="t", products=[])
    conn.execute("INSERT INTO accounts(id, connection_id, institution_name, name, type) VALUES (?,?,?,?,?)",
                 ("plaid:chk", cid, "Chase", "Checking", "depository"))
    conn.executemany("INSERT INTO transactions(id, account_id, posted_date, amount, description) VALUES (?,?,?,?,?)", [
        ("plaid:z1", "plaid:chk", D(3), -600.0, "Zelle payment to Pat 123"),
        ("plaid:z2", "plaid:chk", D(2), 250.0, "Zelle payment from PAT 456"),
        ("plaid:z3", "plaid:chk", D(2), -40.0, "Zelle payment to Sam 789"),
    ])
    categorize_all(conn, rs)
    cats = dict(conn.execute("SELECT id, category FROM transactions").fetchall())
    assert cats == {"plaid:z1": "Household Share", "plaid:z2": "Household Share", "plaid:z3": "P2P Payments"}
    net = conn.execute("SELECT SUM(spend) FROM v_transactions WHERE category='Household Share'").fetchone()[0]
    assert net == pytest.approx(350.0)                          # settle-ups net against each other


def test_budgets_status_and_digest(env):
    from finance_engine.digest import build
    s, conn = env
    sync_categories(conn, load_rules(s.rules_file))
    db.set_budget(conn, "Dining", 100)
    with pytest.raises(ValueError):
        db.set_budget(conn, "Not A Category", 5)
    cid = add_connection(conn, s, provider="plaid", institution="Chase", item_id="i7", access_token="t", products=[])
    conn.execute("INSERT INTO accounts(id, connection_id, institution_name, name, type) VALUES (?,?,?,?,?)",
                 ("plaid:card", cid, "Chase", "Card", "credit"))
    conn.execute("INSERT INTO transactions(id, account_id, posted_date, amount, description) VALUES (?,?,?,?,?)",
                 ("plaid:d1", "plaid:card", date.today().isoformat(), -150.0, "GARDEN RESTAURANT"))
    categorize_all(conn, load_rules(s.rules_file))
    b = conn.execute("SELECT * FROM v_budget_status").fetchone()
    assert (b["category"], b["spent"], b["remaining"], b["status"]) == ("Dining", 150.0, -50.0, "over")
    assert "**Budget:** $150 of $100 used" in build(conn)
    db.set_budget(conn, "Dining", None)
    assert conn.execute("SELECT COUNT(*) FROM budgets").fetchone()[0] == 0
    # yearly budgets aren't monthly; Misc catches lifestyle spending with no budget of its own
    conn.execute("INSERT INTO transactions(id, account_id, posted_date, amount, description) VALUES (?,?,?,?,?)",
                 ("plaid:t1", "plaid:card", date.today().isoformat(), -900.0, "DELTA AIR LINES"))
    categorize_all(conn, load_rules(s.rules_file))
    db.set_budget(conn, "Travel", 5000, "year")
    db.set_budget(conn, "Misc", 200)
    with pytest.raises(ValueError):
        db.set_budget(conn, "Misc", 200, "year")
    assert [r["category"] for r in conn.execute("SELECT * FROM v_budget_status")] == ["Misc"]
    y = conn.execute("SELECT * FROM v_budget_yearly").fetchone()
    assert (y["category"], y["spent"], y["spent_this_month"], y["remaining"], y["status"]) == ("Travel", 900.0, 900.0, 4100.0, "ok")
    misc = conn.execute("SELECT spent FROM v_budget_status").fetchone()[0]
    assert misc == 150.0                   # the dinner (no Dining budget now) counts as Misc; the flight doesn't


def test_backfill_rebuilds_cash_and_card_history(env):
    from finance_engine.history import backfill_balances
    from finance_engine.insights import snapshot
    s, conn = env
    cid = add_connection(conn, s, provider="plaid", institution="Chase", item_id="i6", access_token="t", products=[])
    for aid, typ in (("plaid:chk", "depository"), ("plaid:card", "credit"), ("plaid:inv", "investment")):
        conn.execute("INSERT INTO accounts(id, connection_id, institution_name, name, type) VALUES (?,?,?,?,?)",
                     (aid, cid, "Chase", aid, typ))
    today = date.today().isoformat()
    conn.executemany("INSERT INTO balance_snapshots(account_id, snapshot_date, current) VALUES (?,?,?)",
                     [("plaid:chk", today, 1000.0), ("plaid:card", today, 300.0), ("plaid:inv", today, 5000.0)])
    conn.executemany("INSERT INTO transactions(id, account_id, posted_date, amount, description, is_pending) VALUES (?,?,?,?,?,?)", [
        ("plaid:a", "plaid:chk", D(10), 2000.0, "PAYROLL", 0),        # paycheck in
        ("plaid:b", "plaid:chk", D(5), -500.0, "RENT", 0),
        ("plaid:c", "plaid:card", D(4), -300.0, "STORE", 0),          # card purchase -> owed 300
        ("plaid:d", "plaid:chk", D(1), -99.0, "PENDING THING", 1),    # pending: not in the balance
    ])
    assert backfill_balances(conn) > 0
    bal = lambda a, n: conn.execute("SELECT current FROM balance_snapshots WHERE account_id=? AND snapshot_date=?",  # noqa: E731
                                    (a, D(n))).fetchone()[0]
    assert bal("plaid:chk", 6) == 1500.0 and bal("plaid:chk", 11) == -500.0
    assert bal("plaid:card", 3) == 300.0 and bal("plaid:card", 5) == 0.0
    rows = conn.execute("SELECT date, is_complete FROM v_net_worth_daily ORDER BY date").fetchall()
    assert rows[-1]["is_complete"] == 1 and all(r["is_complete"] == 0 for r in rows[:-1])
    assert snapshot(conn)["net_worth"] == pytest.approx(5700.0)
    assert backfill_balances(conn) == conn.execute(
        "SELECT COUNT(*) FROM balance_snapshots WHERE source='backfill'").fetchone()[0]   # rerun replaces, no dupes


def test_weekly_scores_and_csv(env, tmp_path):
    s, conn = env
    from finance_engine import weekly
    from finance_engine.demo import build
    build(conn, s, months=3)
    n = weekly.record(conn)
    assert n >= 12
    rows = weekly.rows(conn)
    cur = rows[-1]
    assert cur["week_start"] == weekly.week_start(date.today()) and cur["net_worth"] is not None
    # flows per week add up to the ledger's personal spending
    total = conn.execute("SELECT ROUND(SUM(spend), 2) FROM v_transactions WHERE scope='personal' AND date <= date('now','localtime')").fetchone()[0]
    assert abs(sum(r["spend"] or 0 for r in rows) - total) < 1
    assert weekly.record(conn) == n                      # re-running updates in place
    from finance_engine import context
    context.write(conn, tmp_path / "ctx")
    out = (tmp_path / "ctx" / "csv" / "weekly.csv").read_text().splitlines()
    assert out[0].startswith("week_start,net_worth") and len(out) == n + 1


def test_rental_start_month_excludes_setup(env):
    s, conn = env
    from finance_engine import planning
    cid = add_connection(conn, s, provider="plaid", institution="Chase", item_id="i8", access_token="t", products=[])
    conn.execute("INSERT INTO accounts(id, connection_id, institution_name, name, type) VALUES ('plaid:chk', ?, 'X', 'CHK', 'depository')", (cid,))
    first = date.today().replace(day=15)
    rows = []
    for k in range(1, 7):                                  # six full months of payouts, one per month
        d = (first - timedelta(days=30 * k)).replace(day=15).isoformat()
        rows.append((f"plaid:r{k}", "plaid:chk", d, 1000.0 * k, "AIRBNB PAYMENTS ABC PPD"))
    conn.executemany("INSERT INTO transactions(id, account_id, posted_date, amount, description) VALUES (?,?,?,?,?)", rows)
    categorize_all(conn, load_rules(s.rules_file))
    full = planning.rental(conn)
    start = full["months"][-3]["month"]
    db.set_setting(conn, "rental.start_month", start)
    r = planning.rental(conn)
    assert r["since"] == start and all(m["month"] >= start for m in r["months"]) and r["setup_excluded"]
    assert r["n_months"] == 3 < full["n_months"] and r["avg"]["revenue"] * 3 == pytest.approx(r["ttm"]["revenue"])


def test_fin_set_pairs_and_partner_rent_share(env, capsys):
    s, conn = env
    from finance_engine import cli, planning
    cli.main(["set", "partner.rent_share", "0.5", "savings.monthly_target", "8000"])
    cli.main(["set", "fi.multiple", "30"])                      # single key still works
    assert db.get_setting(conn, "partner.rent_share") == 0.5 and db.get_setting(conn, "savings.monthly_target") == 8000
    assert db.get_setting(conn, "fi.multiple") == 30
    with pytest.raises(SystemExit):
        cli.main(["set", "not.a.setting", "1"])
    cid = add_connection(conn, s, provider="plaid", institution="Chase", item_id="i7", access_token="t", products=[])
    conn.execute("INSERT INTO accounts(id, connection_id, institution_name, name, type) VALUES ('plaid:c', ?, 'X', 'CHK', 'depository')", (cid,))
    last = (date.today().replace(day=1) - timedelta(days=5)).isoformat()
    conn.executemany("INSERT INTO transactions(id, account_id, posted_date, amount, description, category) VALUES (?,?,?,?,?,?)",
                     [("plaid:rent", "plaid:c", last, -3000.0, "APARTMENT RENT", "Housing"),
                      ("plaid:share", "plaid:c", last, 4000.0, "ZELLE FROM PARTNER", "Household Share")])
    spend = dict(conn.execute("SELECT id, spend FROM v_transactions").fetchall())
    assert spend["plaid:rent"] == pytest.approx(1500.0) and spend["plaid:share"] == 0
    db.set_setting(conn, "partner.since", date.today().strftime("%Y-%m"))   # arrangement starts after these rows
    spend = dict(conn.execute("SELECT id, spend FROM v_transactions").fetchall())
    assert spend["plaid:rent"] == pytest.approx(3000.0)


def test_context_brief_notes_and_csvs(env, tmp_path):
    s, conn = env
    from finance_engine import context
    from finance_engine.demo import build
    build(conn, s, months=14)
    ctx = tmp_path / "ctx"
    context.add_note(ctx, "Partner pays   half the rent.")
    out = context.write(conn, ctx).read_text()
    for section in ("## Net worth", "## Plan and goals", "## Personal cash flow by month", "## Investments",
                    "## Known gaps and estimates", "## Notes from the owner"):
        assert section in out
    assert "Partner pays half the rent." in out and "nan" not in out.lower().split()
    assert {p.name for p in (ctx / "csv").iterdir()} >= {"transactions.csv", "weekly.csv", "monthly_cashflow.csv"}
    assert len(list((ctx / "history").iterdir())) == 1 and (ctx / "SCHEMA.md").exists()


def test_ira_contribution_detected_and_depreciation(env):
    s, conn = env
    from finance_engine import planning
    cid = add_connection(conn, s, provider="plaid", institution="Schwab", item_id="i6", access_token="t", products=[])
    for aid, sub in (("plaid:ira", "ira"), ("plaid:roth", "roth")):
        conn.execute("INSERT INTO accounts(id, connection_id, institution_name, name, type, subtype) VALUES (?,?,'X',?,'investment',?)",
                     (aid, cid, sub, sub))
    yr = date.today().year
    conn.executemany("INSERT INTO investment_transactions(id, account_id, date, name, type, subtype, amount) VALUES (?,?,?,?,?,?,?)", [
        ("i1", "plaid:ira", f"{yr}-01-05", "IRA PRIOR YEAR CONTRIB", "transfer", "transfer", -7000.0),   # last year's
        ("i2", "plaid:ira", f"{yr}-01-08", "IRA REGULAR CONTRIB - TRANSFER", "transfer", "transfer", -7500.0),
        ("i3", "plaid:roth", f"{yr}-01-09", "IRA ROTH CONV - TRANSFER", "transfer", "transfer", -7500.0)])
    room = {r["name"]: r for r in planning.taxes(conn)["room"]}["Roth / backdoor IRA"]
    assert room["done"] == 7500 and "backdoor done" in room["how"]
    for k, v in {"home.purchase_price": 780000, "home.closing_costs": 20000, "home.improvements": 100000,
                 "home.land_share": 0.5, "rental.depreciation_years": 40}.items():
        db.set_setting(conn, k, v)
    d = planning.depreciation(conn, f"{yr}-01")
    assert d["basis"] == 500000 and d["annual"] == 12500
    assert d["by_year"][str(yr)] == pytest.approx(12500 * 11.5 / 12)            # mid-month convention


def test_bank_moves_hidden_purchases_and_audit(env):
    s, conn = env
    from finance_engine import audit
    cid = add_connection(conn, s, provider="plaid", institution="Bank", item_id="i7", access_token="t", products=[])
    for aid, typ in (("plaid:a", "depository"), ("plaid:b", "depository"), ("plaid:c", "credit")):
        conn.execute("INSERT INTO accounts(id, connection_id, institution_name, name, type) VALUES (?,?,'Bank',?,?)",
                     (aid, cid, aid, typ))
    conn.executemany("""INSERT INTO transactions(id, account_id, posted_date, amount, description, provider_category)
                        VALUES (?,?,?,?,?,?)""", [
        ("m1", "plaid:a", D(10), -8000.0, "SCHWAB BANK TRANSFER", None),            # bank -> bank, not investing
        ("m2", "plaid:b", D(11), 8000.0, "Electronic Deposit", "TRANSFER_IN_OTHER_TRANSFER_IN"),
        ("m3", "plaid:c", D(5), -48.29, "LEVY@ARENA", "TRANSFER_OUT_OTHER_TRANSFER_OUT"),
        ("m4", "plaid:c", D(5), -56.0, "SEOUL MATES", "TRANSFER_OUT_OTHER_TRANSFER_OUT"),
        ("m5", "plaid:a", D(20), -900.0, "CITI CARD CCPYMT", "LOAN_PAYMENTS_CREDIT_CARD_PAYMENT"),
        ("m6", "plaid:b", D(30), -5000.0, "Money Transfer", "TRANSFER_OUT_ACCOUNT_TRANSFER"),
        ("m7", "plaid:b", D(40), 2000.0, "Money Transfer", "TRANSFER_IN_ACCOUNT_TRANSFER"),     # pass-through
        ("m8", "plaid:b", D(39), -2000.0, "Outgoing Wire", "TRANSFER_OUT_WIRE")])
    categorize_all(conn, load_rules(s.rules_file))
    cat = dict(conn.execute("SELECT id, category FROM transactions").fetchall())
    assert cat["m1"] == "Transfer" and cat["m3"] == "Entertainment" and cat["m4"] == "Uncategorized"
    found = {(f["check"], f["what"]) for f in audit.run(conn)}
    assert any(c == "Unlinked card" and w.startswith("Citi Card") for c, w in found)
    assert ("Money out, destination unknown", "Money Transfer") in found
    assert not any(w == "Outgoing Wire" for _, w in found)                          # in-and-out nets to zero
    from finance_engine import planning
    flow = planning.money_flow(conn)                                                 # reconciles to the cent
    for m in flow["monthly"]:
        assert abs(m["profit"] - m["brokerage"] - m["equity"] - m["other_out"] - m["cash"]) < 0.01
    assert abs(flow["recent"]["profit"] - flow["recent"]["revenue"] - flow["recent"]["expenses"]) < 0.01
    assert "paycheck" in flow
    st = flow["statement"]
    prof = next(r for r in st["rows"] if r["kind"] == "profit")
    tots = [r for r in st["rows"] if r["kind"] == "total"]
    assert all(abs(prof["v"][m] - tots[0]["v"][m] - tots[1]["v"][m]) < 0.01 for m in st["months"])


def test_sp500_benchmarks(env):
    s, conn = env
    from finance_engine import market
    fred = "observation_date,SP500\n" + "\n".join(f"{D(n)},{v}" for n, v in ((200, 5000), (100, '.'), (2, 5500)))
    assert market.refresh(conn, transport=httpx.MockTransport(lambda r: httpx.Response(200, text=fred))) == 2
    assert market.refresh(conn) == 0                                                   # cached for the day
    assert market.xirr([("2024-01-01", -100.0), ("2025-01-01", 110.0)]) == pytest.approx(0.1, abs=0.002)
    cid = add_connection(conn, s, provider="plaid", institution="Broker", item_id="i8", access_token="t", products=[])
    conn.execute("""INSERT INTO accounts(id, connection_id, institution_name, name, type, subtype, is_taxable)
                    VALUES ('plaid:brk', ?, 'Broker', 'Brokerage', 'investment', 'brokerage', 1)""", (cid,))
    conn.executemany("INSERT INTO securities(id, ticker, name, type) VALUES (?,?,?,?)",
                     [("s1", "VOO", "Vanguard S&P 500 ETF", "etf"), ("s2", "QQQ", "Invesco QQQ", "etf")])
    conn.executemany("""INSERT INTO holdings_snapshots(account_id, security_id, snapshot_date, quantity, price, value)
                        VALUES ('plaid:brk', ?, ?, ?, ?, ?)""", [("s1", D(1), 10, 600, 6000), ("s2", D(1), 10, 120, 1200)])
    conn.execute("""INSERT INTO investment_transactions(id, account_id, security_id, date, name, type, subtype, quantity, amount)
                    VALUES ('b1', 'plaid:brk', 's2', ?, 'QQQ BUY', 'buy', 'buy', 1, 100)""", (D(200),))
    b = market.holdings_vs_sp(conn)
    q = next(r for r in b["rows"] if r["ticker"] == "QQQ")
    assert next(r for r in b["rows"] if r["ticker"] == "VOO")["is_sp500"]
    assert q["ret"] == pytest.approx(0.2) and q["sp"] == pytest.approx(0.1)
    assert q["ahead"] == pytest.approx(1200 - 1200 * 1.1 / 1.2)                     # ahead of the S&P by 100


def test_reports_server_sync_button(env, monkeypatch):
    s, conn = env
    import threading
    import urllib.error
    import urllib.request
    from http.server import ThreadingHTTPServer
    from finance_engine import reports_server, sync
    s.reports_dir.mkdir(parents=True, exist_ok=True)
    (s.reports_dir / "month.html").write_text("<html><body>hi</body></html>")
    calls = []
    monkeypatch.setattr(sync, "sync_all", lambda c, st: calls.append(1) or [])
    srv = ThreadingHTTPServer(("127.0.0.1", 0), reports_server.make_handler(s, 0))
    port = srv.server_address[1]
    srv.RequestHandlerClass = reports_server.make_handler(s, port)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        page = urllib.request.urlopen(f"http://localhost:{port}/").read().decode()
        assert "hi" in page and "Sync now" in page
        tok = page.split("'X-Token': '")[1].split("'")[0]
        post = lambda t: urllib.request.urlopen(urllib.request.Request(  # noqa: E731
            f"http://localhost:{port}/api/sync", method="POST", headers={"X-Token": t}))
        with pytest.raises(urllib.error.HTTPError):                       # no token, no sync
            post("wrong")
        assert json.loads(post(tok).read()) == {"connections": []} and calls == [1]
        with pytest.raises(urllib.error.HTTPError):                       # other Host names are refused
            urllib.request.urlopen(urllib.request.Request(f"http://127.0.0.1:{port}/", headers={"Host": "evil.test"}))
        with pytest.raises(urllib.error.HTTPError):
            urllib.request.urlopen(f"http://localhost:{port}/../.env")
    finally:
        srv.shutdown()


def test_homeowner_without_rental(env):
    """No rental scope: the mortgage is your home's, its principal is equity, and rental parts stay hidden."""
    s, conn = env
    from finance_engine import dashboard, planning
    s.rules_file.with_name("rules.local.yaml").write_text("rules: []\n")      # no scopes: an ordinary homeowner
    cid = add_connection(conn, s, provider="plaid", institution="Bank", item_id="ih", access_token="t", products=[])
    conn.execute("INSERT INTO accounts(id, connection_id, institution_name, name, type) VALUES ('plaid:chk', ?, 'Bank', 'CHK', 'depository')", (cid,))
    last = (date.today().replace(day=1) - timedelta(days=10)).isoformat()
    conn.executemany("INSERT INTO transactions(id, account_id, posted_date, amount, description) VALUES (?,?,?,?,?)", [
        ("plaid:pay", "plaid:chk", last, 6000.0, "ACME PAYROLL"),
        ("plaid:mtg", "plaid:chk", last, -2500.0, "LENDER MTGE PAYMT")])
    first = (date.today().replace(day=1) - timedelta(days=400)).strftime("%Y-%m")
    for k, v in (("mortgage.principal", 300000), ("mortgage.rate", 6.0), ("mortgage.first_payment", first)):
        db.set_setting(conn, k, v)
    categorize_all(conn, load_rules(s.rules_file))
    assert conn.execute("SELECT scope FROM transactions WHERE id = 'plaid:mtg'").fetchone()[0] == "personal"
    m = next(x for x in planning.money_flow(conn)["monthly"] if x["month"] == last[:7])
    lines = {r["line"] for r in planning.money_flow(conn)["statement"]["rows"]}
    assert "Home mortgage interest" in lines and not any(l.startswith("Rental") for l in lines)
    assert m["equity"] > 0 and m["profit"] == pytest.approx(6000 - 2500 + m["equity"])     # principal isn't spending
    assert dashboard.collect(conn)["has_rental"] is False


def test_demo_with_rental_is_labelled(env, tmp_path):
    """`fin demo` fills the rental pages too, and every page says the numbers are made up."""
    s, conn = env
    from finance_engine import dashboard
    from finance_engine.demo import build
    build(conn, s, rental=True)
    data = dashboard.collect(conn)
    assert data["demo"] and data["has_rental"] and data["rental_biz"]["stays"]["count"] > 50
    assert data["rental_biz"]["match"]["diff"] == [] and data["rental_biz"]["match"]["extra"] == []
    assert dashboard.rental_data(data)["demo"] is True
    assert conn.execute("SELECT COUNT(*) FROM transactions WHERE category='Uncategorized'").fetchone()[0] == 0
