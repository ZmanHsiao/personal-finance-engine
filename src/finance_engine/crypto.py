"""Encrypt provider access tokens at rest with a local Fernet key.

The key lives OUTSIDE the repo and the data dir (default ~/.config/finance-engine/master.key),
so a copied database or backup alone cannot reveal tokens. Losing the key means losing the
tokens, which for Plaid Trial means burning Item slots, so back the key up (password manager).
"""

from __future__ import annotations

import os
from pathlib import Path

from cryptography.fernet import Fernet


class KeyMissing(RuntimeError):
    pass


def create_key(path: Path) -> bool:
    """Create the key if absent. Returns True if a new key was written."""
    if path.exists():
        return False
    path.parent.mkdir(parents=True, exist_ok=True)
    os.chmod(path.parent, 0o700)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "wb") as f:
        f.write(Fernet.generate_key())
    return True


def _fernet(path: Path) -> Fernet:
    if not path.exists():
        raise KeyMissing(f"Encryption key not found at {path}. Run `fin init` first.")
    return Fernet(path.read_bytes().strip())


def encrypt(path: Path, plaintext: str) -> bytes:
    return _fernet(path).encrypt(plaintext.encode())


def decrypt(path: Path, token: bytes) -> str:
    return _fernet(path).decrypt(token).decode()
