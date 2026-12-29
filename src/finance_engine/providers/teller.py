"""Teller adapter (Chase, Amex, most US banks/cards). https://teller.io/docs/api

Auth: HTTP Basic with the enrollment access token as username; mTLS client certificate
in development/production (not needed in sandbox). Teller has no sync cursor, so each run
re-reads a trailing window and reconciles pending transactions that disappeared.
"""

from __future__ import annotations

import json
import re
from datetime import date, timedelta

import httpx

from .base import Account, ProviderError, ReauthRequired, SyncResult, Txn

BASE_URL = "https://api.teller.io"
PAGE_SIZE = 250
REFRESH_WINDOW_DAYS = 45          # re-read this far back on incremental syncs
_PAYMENT_RE = re.compile(r"payment|autopay|thank you|pymt", re.I)


def _f(v) -> float | None:
    try:
        return float(v) if v is not None and v != "" else None
    except (TypeError, ValueError):
        return None


class TellerClient:
    def __init__(self, access_token: str, env: str, cert=None, key=None, transport=None):
        cert_pair = (str(cert), str(key)) if (cert and key and env != "sandbox") else None
        self._http = httpx.Client(
            base_url=BASE_URL,
            auth=(access_token, ""),
            cert=cert_pair,
            timeout=60,
            transport=transport,
        )

    def get(self, path: str, **params):
        r = self._http.get(path, params={k: v for k, v in params.items() if v is not None})
        if r.status_code >= 400:
            try:
                err = r.json().get("error", {})
            except ValueError:
                err = {}
            code = err.get("code", "") or ""
            # Docs: disconnected enrollments return 404 enrollment.disconnected.*; 403 = token revoked.
            if code.startswith("enrollment.disconnected") or r.status_code == 403:
                raise ReauthRequired(f"Teller: {code} — {err.get('message', '')}")
            raise ProviderError(f"Teller {r.status_code} {path}: {code} {err.get('message', '')}".strip())
        return r.json()

    def close(self):
        self._http.close()


def _account_type(t: str) -> str:
    return {"depository": "depository", "credit": "credit"}.get(t, "other")


def fetch(client: TellerClient, *, initial: bool, sign_flips: dict[str, int]) -> tuple[SyncResult, dict[str, int]]:
    """Return normalized data plus the (possibly updated) per-account sign_flip map."""
    res = SyncResult()
    flips = dict(sign_flips)
    since = None if initial else (date.today() - timedelta(days=REFRESH_WINDOW_DAYS)).isoformat()

    for a in client.get("/accounts"):
        if a.get("status") != "open":
            continue
        acct = Account(
            provider_id=a["id"],
            name=a.get("name") or a.get("subtype") or "Account",
            type=_account_type(a.get("type", "")),
            subtype=(a.get("subtype") or "").replace("_", " ") or None,
            mask=a.get("last_four"),
            currency=a.get("currency") or "USD",
        )
        try:
            bal = client.get(f"/accounts/{a['id']}/balances")
            ledger, avail = _f(bal.get("ledger")), _f(bal.get("available"))
            if acct.type == "credit":
                acct.current = abs(ledger) if ledger is not None else None
                acct.available = avail
                if ledger is not None and avail is not None:
                    acct.credit_limit = round(abs(ledger) + avail, 2)
            else:
                acct.current, acct.available = ledger, avail
        except ProviderError as e:  # balances can be unsupported for some accounts
            res.warnings.append(f"{acct.name}: balance unavailable ({e})")
        res.accounts.append(acct)

        raw = _fetch_transactions(client, a["id"], since)
        flip = flips.get(a["id"], 0)
        if acct.type == "credit":
            payments = [_f(t["amount"]) for t in raw if _PAYMENT_RE.search(t.get("description", ""))]
            payments = [p for p in payments if p]
            if payments:
                # Card payments are money IN to the card account; if Teller reports them
                # negative, this account uses the opposite sign convention.
                flip = 1 if sum(1 for p in payments if p < 0) > len(payments) / 2 else 0
                flips[a["id"]] = flip
        for t in raw:
            amt = _f(t.get("amount")) or 0.0
            details = t.get("details") or {}
            res.upserts.append(Txn(
                provider_id=t["id"],
                account_provider_id=a["id"],
                posted_date=t["date"],
                amount=-amt if flip else amt,
                description=t.get("description") or "",
                merchant_raw=((details.get("counterparty") or {}).get("name")),
                provider_category=details.get("category"),
                is_pending=t.get("status") == "pending",
                raw_json=json.dumps(t, separators=(",", ":")),
            ))
        res.reconcile_windows[a["id"]] = since or "0000-00-00"
    return res, flips


def _fetch_transactions(client: TellerClient, account_id: str, since: str | None) -> list[dict]:
    out: list[dict] = []
    from_id = None
    while True:
        page = client.get(f"/accounts/{account_id}/transactions", count=PAGE_SIZE, from_id=from_id,
                          start_date=since)
        if not page:
            break
        for t in page:
            if since and t["date"] < since:
                return out
            out.append(t)
        if len(page) < PAGE_SIZE:
            break
        from_id = page[-1]["id"]
    return out
