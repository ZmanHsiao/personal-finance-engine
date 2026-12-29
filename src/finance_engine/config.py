"""Settings loaded from environment / .env. Nothing secret is ever logged."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

from dotenv import load_dotenv

PROJECT_ROOT = Path(__file__).resolve().parents[2]


def _path(value: str) -> Path:
    p = Path(os.path.expanduser(value))
    return p if p.is_absolute() else PROJECT_ROOT / p


@dataclass(frozen=True)
class Settings:
    db_path: Path
    key_file: Path
    rules_file: Path
    reports_dir: Path
    backups_dir: Path

    teller_app_id: str
    teller_env: str
    teller_cert: Path | None
    teller_key: Path | None

    plaid_client_id: str
    plaid_secret: str
    plaid_env: str
    plaid_redirect_uri: str

    ntfy_topic: str
    discord_webhook: str

    @property
    def context_dir(self) -> Path:
        """Portable brief + CSVs for any AI; lives next to the database (data/context)."""
        return self.db_path.parent / "context"

    @property
    def teller_configured(self) -> bool:
        return bool(self.teller_app_id)

    @property
    def plaid_configured(self) -> bool:
        return bool(self.plaid_client_id and self.plaid_secret)


def load_settings() -> Settings:
    load_dotenv(PROJECT_ROOT / ".env", override=True)   # re-read on every call: long-lived servers see edits
    env = os.environ.get
    cert = env("TELLER_CERT_PATH", "")
    key = env("TELLER_KEY_PATH", "")
    db_path = _path(env("FIN_DB", "data/ledger.db"))
    data_dir = db_path.parent                       # reports and backups sit beside the db (tests stay in tmp)
    return Settings(
        db_path=db_path,
        key_file=_path(env("FIN_KEY_FILE", "~/.config/finance-engine/master.key")),
        rules_file=_path(env("FIN_RULES", "rules.yaml")),
        reports_dir=data_dir / "reports",
        backups_dir=data_dir / "backups",
        teller_app_id=env("TELLER_APP_ID", ""),
        teller_env=env("TELLER_ENV", "sandbox"),
        teller_cert=_path(cert) if cert else None,
        teller_key=_path(key) if key else None,
        plaid_client_id=env("PLAID_CLIENT_ID", ""),
        plaid_secret=env("PLAID_SECRET", ""),
        plaid_env=env("PLAID_ENV", "sandbox"),
        plaid_redirect_uri=env("PLAID_REDIRECT_URI", ""),
        ntfy_topic=env("NTFY_TOPIC", ""),
        discord_webhook=env("DISCORD_WEBHOOK_URL", ""),
    )
