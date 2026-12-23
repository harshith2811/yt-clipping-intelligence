"""Portable AES-256-GCM Social Token Vault (Architecture V3.1, Invariants 1 & 4).

Derives an encryption key from a user passphrase using PBKDF2-HMAC-SHA256 (600,000 iterations).
Protects OAuth refresh tokens with authenticated AES-256-GCM encryption.
"""

from __future__ import annotations

import base64
import json
import logging
import os
from pathlib import Path
from typing import Any, Dict

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.pbkdf2 import PBKDF2HMAC

logger = logging.getLogger("ytc.edge.vault")

VAULT_VERSION = 1
PBKDF2_ITERATIONS = 600_000


class VaultError(ValueError):
    """Raised for any vault authentication, decryption or format error."""


def _b64e(data: bytes) -> str:
    return base64.b64encode(data).decode("ascii")


def _b64d(data: str) -> bytes:
    return base64.b64decode(data.encode("ascii"), validate=True)


def _derive_key(passphrase: str, salt: bytes) -> bytes:
    kdf = PBKDF2HMAC(
        algorithm=hashes.SHA256(),
        length=32,
        salt=salt,
        iterations=PBKDF2_ITERATIONS,
    )
    return kdf.derive(passphrase.encode("utf-8"))


def encrypt_vault(tokens: Dict[str, Any], passphrase: str) -> str:
    """Encrypt a dictionary of social OAuth tokens into a JSON vault envelope."""
    if not passphrase:
        raise VaultError("Passphrase cannot be empty")

    salt = os.urandom(16)
    nonce = os.urandom(12)
    key = _derive_key(passphrase, salt)

    plaintext = json.dumps(tokens, sort_keys=True, ensure_ascii=False).encode("utf-8")
    aesgcm = AESGCM(key)
    # Associated data binds version and KDF
    ad = f"ytc-vault-v{VAULT_VERSION}".encode("utf-8")
    ciphertext = aesgcm.encrypt(nonce, plaintext, ad)

    envelope = {
        "vault_version": VAULT_VERSION,
        "kdf": "PBKDF2-HMAC-SHA256",
        "iterations": PBKDF2_ITERATIONS,
        "salt": _b64e(salt),
        "nonce": _b64e(nonce),
        "ciphertext": _b64e(ciphertext),
    }
    return json.dumps(envelope, indent=2)


def decrypt_vault(vault_json: str, passphrase: str) -> Dict[str, Any]:
    """Decrypt and verify a JSON vault envelope using the user passphrase."""
    if not passphrase:
        raise VaultError("Passphrase cannot be empty")

    try:
        envelope = json.loads(vault_json)
        version = envelope.get("vault_version")
        if version != VAULT_VERSION:
            raise VaultError(f"Unsupported vault version: {version}")

        salt = _b64d(envelope["salt"])
        nonce = _b64d(envelope["nonce"])
        ciphertext = _b64d(envelope["ciphertext"])
    except (KeyError, json.JSONDecodeError, ValueError) as exc:
        raise VaultError(f"Malformed vault file: {exc}") from exc

    key = _derive_key(passphrase, salt)
    aesgcm = AESGCM(key)
    ad = f"ytc-vault-v{version}".encode("utf-8")

    try:
        plaintext = aesgcm.decrypt(nonce, ciphertext, ad)
    except InvalidTag as exc:
        raise VaultError("Vault decryption failed: wrong passphrase or corrupted/tampered file") from exc

    try:
        return json.loads(plaintext.decode("utf-8"))
    except Exception as exc:
        raise VaultError(f"Decrypted vault payload is not valid JSON: {exc}") from exc


def export_vault_file(file_path: Path | str, tokens: Dict[str, Any], passphrase: str) -> None:
    """Export tokens to an encrypted vault file."""
    content = encrypt_vault(tokens, passphrase)
    path = Path(file_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    logger.info("Exported social token vault to %s", path)


def import_vault_file(file_path: Path | str, passphrase: str) -> Dict[str, Any]:
    """Import and decrypt tokens from a vault file."""
    path = Path(file_path)
    if not path.is_file():
        raise FileNotFoundError(f"Vault file not found: {path}")
    content = path.read_text(encoding="utf-8")
    tokens = decrypt_vault(content, passphrase)
    logger.info("Successfully decrypted social token vault from %s", path)
    return tokens
