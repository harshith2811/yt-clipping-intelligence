"""Hardware identity and credential storage (Invariants 1 & 4).

Stores Ed25519 identity key, X25519 box key, and device tokens in the Windows Credential
Manager (via keyring), falling back to local protected file storage when running headlessly.
"""

from __future__ import annotations

import base64
import json
import logging
import os
import sys
from pathlib import Path
from typing import Optional, Tuple

import keyring
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey


logger = logging.getLogger("ytc.edge.keychain")

SERVICE_NAME = "YTClipper"
IDENTITY_KEY_NAME = "IdentityKeys"
DEVICE_TOKEN_NAME = "DeviceToken"


def _default_keys_dir() -> Path:
    if sys.platform == "win32":
        base = os.getenv("LOCALAPPDATA", str(Path.home() / "AppData" / "Local"))
        return Path(base) / "YTClipper" / "data"
    return Path.home() / ".config" / "ytclipper"


def _fallback_file_path() -> Path:
    dir_path = _default_keys_dir()
    dir_path.mkdir(parents=True, exist_ok=True)
    return dir_path / ".keychain.bin"


def _dpapi_protect(plaintext: bytes) -> bytes:
    """Encrypt sensitive bytes at rest using Windows DPAPI (CryptProtectData)."""
    import ctypes
    from ctypes import wintypes

    class DATA_BLOB(ctypes.Structure):
        _fields_ = [("cbData", wintypes.DWORD), ("pbData", ctypes.POINTER(ctypes.c_byte))]

    blob_in = DATA_BLOB(len(plaintext), ctypes.cast(ctypes.create_string_buffer(plaintext), ctypes.POINTER(ctypes.c_byte)))
    blob_out = DATA_BLOB()
    if not ctypes.windll.crypt32.CryptProtectData(ctypes.byref(blob_in), None, None, None, None, 0, ctypes.byref(blob_out)):
        raise OSError("DPAPI CryptProtectData failed")
    result = ctypes.string_at(blob_out.pbData, blob_out.cbData)
    ctypes.windll.kernel32.LocalFree(blob_out.pbData)
    return result


def _dpapi_unprotect(ciphertext: bytes) -> bytes:
    """Decrypt sensitive bytes using Windows DPAPI (CryptUnprotectData)."""
    import ctypes
    from ctypes import wintypes

    class DATA_BLOB(ctypes.Structure):
        _fields_ = [("cbData", wintypes.DWORD), ("pbData", ctypes.POINTER(ctypes.c_byte))]

    blob_in = DATA_BLOB(len(ciphertext), ctypes.cast(ctypes.create_string_buffer(ciphertext), ctypes.POINTER(ctypes.c_byte)))
    blob_out = DATA_BLOB()
    if not ctypes.windll.crypt32.CryptUnprotectData(ctypes.byref(blob_in), None, None, None, None, 0, ctypes.byref(blob_out)):
        raise OSError("DPAPI CryptUnprotectData failed")
    result = ctypes.string_at(blob_out.pbData, blob_out.cbData)
    ctypes.windll.kernel32.LocalFree(blob_out.pbData)
    return result


def _save_fallback(data: dict[str, str]) -> None:
    path = _fallback_file_path()
    raw = json.dumps(data).encode("utf-8")
    if sys.platform == "win32":
        encrypted = _dpapi_protect(raw)
        path.write_bytes(encrypted)
    else:
        # Created private from the first byte; never world-readable, even briefly.
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "wb") as fh:
            os.fchmod(fd, 0o600)
            fh.write(raw)

    # Clean up legacy unencrypted plaintext file if it exists
    legacy = path.parent / ".keychain.json"
    if legacy.is_file():
        try:
            legacy.unlink()
        except Exception:
            pass


def _load_fallback() -> dict[str, str]:
    path = _fallback_file_path()
    if path.is_file():
        try:
            raw_bytes = path.read_bytes()
            if sys.platform == "win32":
                raw_bytes = _dpapi_unprotect(raw_bytes)
            return json.loads(raw_bytes.decode("utf-8"))
        except Exception as exc:
            logger.warning("Failed to decrypt secure fallback keychain: %s", exc)
            return {}
    return {}


def store_secret(name: str, value: str) -> None:
    """Store a secret in OS Credential Manager, falling back to local protected file."""
    try:
        keyring.set_password(SERVICE_NAME, name, value)
    except Exception as exc:
        logger.warning("OS credential store unavailable (%s); using the protected fallback file", type(exc).__name__)
        data = _load_fallback()
        data[name] = value
        _save_fallback(data)


def load_secret(name: str) -> Optional[str]:
    """Retrieve a secret from OS Credential Manager or fallback file."""
    try:
        val = keyring.get_password(SERVICE_NAME, name)
        if val is not None:
            return val
    except Exception as exc:
        logger.debug("keyring.get_password failed (%s), trying fallback storage", exc)
    data = _load_fallback()
    return data.get(name)


def delete_secret(name: str) -> None:
    """Remove a secret from OS Credential Manager and fallback file."""
    try:
        keyring.delete_password(SERVICE_NAME, name)
    except Exception:
        pass
    data = _load_fallback()
    if name in data:
        del data[name]
        _save_fallback(data)


def get_or_create_identity() -> Tuple[Ed25519PrivateKey, X25519PrivateKey]:
    """Load or generate the edge workstation's persistent cryptographic keys."""
    serialized = load_secret(IDENTITY_KEY_NAME)
    if serialized:
        try:
            blob = json.loads(serialized)
            ed_raw = base64.b64decode(blob["ed25519"])
            x_raw = base64.b64decode(blob["x25519"])
            ed_key = Ed25519PrivateKey.from_private_bytes(ed_raw)
            x_key = X25519PrivateKey.from_private_bytes(x_raw)
            return ed_key, x_key
        except Exception as exc:
            logger.warning("Corrupted stored identity keys (%s), regenerating...", exc)

    # Generate new keypair
    ed_key = Ed25519PrivateKey.generate()
    x_key = X25519PrivateKey.generate()

    ed_raw = ed_key.private_bytes(
        serialization.Encoding.Raw, serialization.PrivateFormat.Raw, serialization.NoEncryption()
    )
    x_raw = x_key.private_bytes(
        serialization.Encoding.Raw, serialization.PrivateFormat.Raw, serialization.NoEncryption()
    )

    blob = {
        "ed25519": base64.b64encode(ed_raw).decode("ascii"),
        "x25519": base64.b64encode(x_raw).decode("ascii"),
    }
    store_secret(IDENTITY_KEY_NAME, json.dumps(blob))
    logger.info("Generated new Ed25519 and X25519 identity keypairs for this workstation")
    return ed_key, x_key


def get_device_token() -> Optional[str]:
    """Retrieve the active device bearer token."""
    return load_secret(DEVICE_TOKEN_NAME)


def set_device_token(token: str) -> None:
    """Save the authenticated device token."""
    store_secret(DEVICE_TOKEN_NAME, token)


def clear_device_token() -> None:
    """Delete the device token (unpair)."""
    delete_secret(DEVICE_TOKEN_NAME)
