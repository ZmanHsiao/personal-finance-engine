"""Provider-neutral records. Adapters (Teller, Plaid, future CSV) emit these; the sync
engine writes them. Amounts are already normalized: < 0 money out, > 0 money in."""

from __future__ import annotations

from dataclasses import dataclass, field


class ReauthRequired(Exception):
    """The institution needs the user to log in again (Plaid ITEM_LOGIN_REQUIRED, Teller disconnect)."""


class ProviderError(Exception):
    pass


@dataclass
class Account:
    provider_id: str
    name: str
    type: str                       # depository | credit | investment | loan | other
    subtype: str | None = None
    official_name: str | None = None
    mask: str | None = None
    currency: str = "USD"
    current: float | None = None    # balance as reported (owed amount for credit/loan)
    available: float | None = None
    credit_limit: float | None = None


@dataclass
class Txn:
    provider_id: str
    account_provider_id: str
    posted_date: str
    amount: float
    description: str
    merchant_raw: str | None = None
    provider_category: str | None = None
    authorized_date: str | None = None
    is_pending: bool = False
    currency: str = "USD"
    raw_json: str | None = None


@dataclass
class Security:
    provider_id: str
    ticker: str | None
    name: str | None
    type: str | None
    close_price: float | None = None
    close_price_as_of: str | None = None
    is_cash_equivalent: bool = False


@dataclass
class Holding:
    account_provider_id: str
    security_provider_id: str
    quantity: float | None
    price: float | None
    value: float | None
    cost_basis: float | None


@dataclass
class InvTxn:
    provider_id: str
    account_provider_id: str
    security_provider_id: str | None
    date: str
    name: str | None
    type: str | None
    subtype: str | None
    quantity: float | None
    price: float | None
    amount: float | None
    fees: float | None


@dataclass
class SyncResult:
    accounts: list[Account] = field(default_factory=list)
    upserts: list[Txn] = field(default_factory=list)
    removed_ids: list[str] = field(default_factory=list)          # provider txn ids
    # Teller has no cursor: within (account, window_start..) any pending txn we did not
    # see again is gone (it posted under a new id, or was voided).
    reconcile_windows: dict[str, str] = field(default_factory=dict)  # account_provider_id -> start date
    new_cursor: str | None = None
    securities: list[Security] = field(default_factory=list)
    holdings: list[Holding] = field(default_factory=list)
    inv_txns: list[InvTxn] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
