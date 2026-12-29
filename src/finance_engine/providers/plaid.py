"""Plaid adapter (Schwab, Fidelity, any brokerage). Plain REST via httpx.

PLAID TRIAL = 10 LIFETIME ITEMS. This module intentionally has NO /item/remove call.
Re-auth uses Link update mode (same access_token, no new Item).
"""

from __future__ import annotations

import json
from datetime import date, timedelta

import httpx

from .base import (Account, Holding, InvTxn, ProviderError, ReauthRequired, Security,
                   SyncResult, Txn)

HOSTS = {
    "sandbox": "https://sandbox.plaid.com",
    "production": "https://production.plaid.com",
}
REAUTH_CODES = {"ITEM_LOGIN_REQUIRED", "PENDING_DISCONNECT", "ACCESS_NOT_GRANTED", "NO_ACCOUNTS"}
SKIP_PRODUCT_CODES = {"PRODUCTS_NOT_SUPPORTED", "PRODUCT_NOT_READY", "NO_INVESTMENT_ACCOUNTS",
                      "ADDITIONAL_CONSENT_REQUIRED", "INVALID_PRODUCT", "PRODUCTS_NOT_READY",
                      "NO_INVESTMENT_AUTH_ACCOUNTS"}


class PlaidApiError(ProviderError):
    def __init__(self, code: str, message: str):
        super().__init__(f"Plaid {code}: {message}")
        self.code = code


class PlaidClient:
    def __init__(self, client_id: str, secret: str, env: str, transport=None):
        if env not in HOSTS:
            raise ValueError(f"PLAID_ENV must be one of {list(HOSTS)}")
        self.env = env
        self._auth = {"client_id": client_id, "secret": secret}
        self._http = httpx.Client(base_url=HOSTS[env], timeout=60, transport=transport)

    def post(self, path: str, body: dict) -> dict:
        r = self._http.post(path, json={**self._auth, **body})
        data = r.json()
        if r.status_code >= 400:
            code = data.get("error_code", "UNKNOWN")
            msg = data.get("error_message", "")
            if code in REAUTH_CODES:
                raise ReauthRequired(f"Plaid {code}: {msg}")
            raise PlaidApiError(code, msg)
        return data

    def close(self):
        self._http.close()

    # ---- Link -----------------------------------------------------------------------
    def link_token(self, *, products: list[str], access_token: str | None = None,
                   redirect_uri: str = "", add_products: list[str] | None = None) -> str:
        body: dict = {
            "client_name": "Personal Finance Engine",
            "language": "en",
            "country_codes": ["US"],
            "user": {"client_user_id": "local-user"},
        }
        if access_token:                       # update mode: refresh login, keep the Item
            body["access_token"] = access_token
            if add_products:                   # ask the user to consent to more products (same Item)
                body["additional_consented_products"] = add_products
        else:
            body["products"] = products
            if "transactions" in products:
                body["transactions"] = {"days_requested": 730}
        if redirect_uri:
            body["redirect_uri"] = redirect_uri
        return self.post("/link/token/create", body)["link_token"]

    def exchange(self, public_token: str) -> tuple[str, str]:
        d = self.post("/item/public_token/exchange", {"public_token": public_token})
        return d["access_token"], d["item_id"]

    def sandbox_public_token(self, institution_id: str, products: list[str]) -> str:
        assert self.env == "sandbox"
        return self.post("/sandbox/public_token/create",
                         {"institution_id": institution_id, "initial_products": products})["public_token"]


def _norm_type(t: str | None) -> str:
    return t if t in ("depository", "credit", "investment", "loan") else "other"


TAX_ADVANTAGED = {"401k", "403b", "457b", "ira", "roth", "roth 401k", "sep ira", "simple ira",
                  "hsa", "529", "keogh", "pension", "retirement", "sarsep", "tfsa", "rrsp", "lif",
                  "education savings account", "health reimbursement arrangement", "thrift savings plan"}


def is_taxable(subtype: str | None) -> int | None:
    if not subtype:
        return None
    return 0 if subtype.lower() in TAX_ADVANTAGED else 1


def fetch(client: PlaidClient, access_token: str, *, cursor: str | None, products: set[str],
          initial: bool) -> SyncResult:
    res = SyncResult()

    acc = client.post("/accounts/get", {"access_token": access_token})
    for a in acc["accounts"]:
        b = a.get("balances") or {}
        res.accounts.append(Account(
            provider_id=a["account_id"], name=a.get("name") or "Account",
            official_name=a.get("official_name"), type=_norm_type(a.get("type")),
            subtype=a.get("subtype"), mask=a.get("mask"),
            currency=b.get("iso_currency_code") or "USD",
            current=b.get("current"), available=b.get("available"), credit_limit=b.get("limit"),
        ))
    item = acc.get("item") or {}
    item_products = set(item.get("products") or []) | set(item.get("consented_products") or []) | products

    if "transactions" in item_products:
        try:
            _sync_transactions(client, access_token, cursor, res)
        except PlaidApiError as e:
            if e.code not in SKIP_PRODUCT_CODES:
                raise
            res.warnings.append(str(e))
            res.new_cursor = cursor

    has_inv_accounts = any(a.type == "investment" for a in res.accounts)
    if has_inv_accounts and "investments" not in item_products:
        res.warnings.append("Investment accounts found but investments access not granted; "
                            "click 'Grant investments access' on the connect page (no new slot).")
    if "investments" in item_products:
        try:
            _investments(client, access_token, res, initial)
        except PlaidApiError as e:
            if e.code not in SKIP_PRODUCT_CODES:
                raise
            res.warnings.append(str(e))
    return res


def _to_txn(t: dict) -> Txn:
    pfc = t.get("personal_finance_category") or {}
    return Txn(
        provider_id=t["transaction_id"],
        account_provider_id=t["account_id"],
        posted_date=t["date"],
        authorized_date=t.get("authorized_date"),
        amount=-float(t["amount"]),               # Plaid: positive = money out
        description=t.get("name") or t.get("original_description") or "",
        merchant_raw=t.get("merchant_name"),
        provider_category=pfc.get("detailed") or pfc.get("primary"),
        is_pending=bool(t.get("pending")),
        currency=t.get("iso_currency_code") or "USD",
        raw_json=json.dumps(t, separators=(",", ":"), default=str),
    )


def _sync_transactions(client: PlaidClient, access_token: str, cursor: str | None, res: SyncResult):
    for _attempt in range(3):
        added, modified, removed = [], [], []
        cur = cursor
        try:
            while True:
                body = {"access_token": access_token, "count": 500}
                if cur:
                    body["cursor"] = cur
                d = client.post("/transactions/sync", body)
                added += d["added"]
                modified += d["modified"]
                removed += [r["transaction_id"] for r in d["removed"]]
                cur = d["next_cursor"]
                if not d["has_more"]:
                    break
        except PlaidApiError as e:
            if e.code == "TRANSACTIONS_SYNC_MUTATION_DURING_PAGINATION":
                continue                     # restart the whole pagination from the original cursor
            raise
        res.upserts += [_to_txn(t) for t in added + modified]
        res.removed_ids += removed
        res.new_cursor = cur
        return
    raise ProviderError("Plaid transactions/sync kept mutating during pagination; try again later")


def _investments(client: PlaidClient, access_token: str, res: SyncResult, initial: bool):
    h = client.post("/investments/holdings/get", {"access_token": access_token})
    secs = {s["security_id"]: s for s in h.get("securities", [])}
    for hd in h.get("holdings", []):
        res.holdings.append(Holding(
            account_provider_id=hd["account_id"], security_provider_id=hd["security_id"],
            quantity=hd.get("quantity"), price=hd.get("institution_price"),
            value=hd.get("institution_value"), cost_basis=hd.get("cost_basis"),
        ))

    end = date.today()
    start = end - timedelta(days=730 if initial else 45)
    offset, total = 0, None
    while total is None or offset < total:
        d = client.post("/investments/transactions/get", {
            "access_token": access_token, "start_date": start.isoformat(), "end_date": end.isoformat(),
            "options": {"count": 500, "offset": offset},
        })
        total = d.get("total_investment_transactions", 0)
        for s in d.get("securities", []):
            secs.setdefault(s["security_id"], s)
        batch = d.get("investment_transactions", [])
        for t in batch:
            res.inv_txns.append(InvTxn(
                provider_id=t["investment_transaction_id"], account_provider_id=t["account_id"],
                security_provider_id=t.get("security_id"), date=t["date"], name=t.get("name"),
                type=t.get("type"), subtype=t.get("subtype"), quantity=t.get("quantity"),
                price=t.get("price"), amount=t.get("amount"), fees=t.get("fees"),
            ))
        if not batch:
            break
        offset += len(batch)

    for s in secs.values():
        res.securities.append(Security(
            provider_id=s["security_id"], ticker=s.get("ticker_symbol"), name=s.get("name"),
            type=s.get("type"), close_price=s.get("close_price"),
            close_price_as_of=s.get("close_price_as_of"),
            is_cash_equivalent=bool(s.get("is_cash_equivalent")),
        ))
