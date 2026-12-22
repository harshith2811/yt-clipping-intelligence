"""
Pairing cryptography shared by the edge worker and the cloud control plane.

* Device identity: Ed25519 (RFC 8032). The worker signs the canonical pairing
  message (``WorkerPairRequest.signing_message``) with its long-lived identity key.
* Token delivery: the cloud seals the freshly minted 256-bit device token to the
  worker's X25519 box key using ephemeral-static ECDH, HKDF-SHA256 and AES-256-GCM.
  The device id is bound in as associated data, so an envelope cannot be replayed
  against a different device record.

Keys travel as DER SubjectPublicKeyInfo encoded with standard base64.
"""

from __future__ import annotations

import base64
import binascii
import hmac
import os

from cryptography.exceptions import InvalidSignature, InvalidTag
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey
from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey, X25519PublicKey
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

from .worker_protocol import SealedEnvelope

_HKDF_INFO = b"ytc-pair-v1/device-token"
_ZERO_SHARED_SECRET = bytes(32)


class PairingCryptoError(ValueError):
    """Raised for any malformed key, bad signature, or failed decryption."""


def _b64decode(value: str) -> bytes:
    try:
        return base64.b64decode(value.encode("ascii"), validate=True)
    except (binascii.Error, UnicodeEncodeError) as exc:
        raise PairingCryptoError("invalid base64 encoding") from exc


def _b64encode(raw: bytes) -> str:
    return base64.b64encode(raw).decode("ascii")


def encode_public_key(key: Ed25519PublicKey | X25519PublicKey) -> str:
    der = key.public_bytes(serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo)
    return _b64encode(der)


def load_ed25519_public_key(encoded: str) -> Ed25519PublicKey:
    try:
        key = serialization.load_der_public_key(_b64decode(encoded))
    except ValueError as exc:
        raise PairingCryptoError("unparseable Ed25519 public key") from exc
    if not isinstance(key, Ed25519PublicKey):
        raise PairingCryptoError("public_key is not an Ed25519 key")
    return key


def load_x25519_public_key(encoded: str) -> X25519PublicKey:
    try:
        key = serialization.load_der_public_key(_b64decode(encoded))
    except ValueError as exc:
        raise PairingCryptoError("unparseable X25519 public key") from exc
    if not isinstance(key, X25519PublicKey):
        raise PairingCryptoError("box_public_key is not an X25519 key")
    return key


def sign_message(private_key: Ed25519PrivateKey, message: bytes) -> str:
    return _b64encode(private_key.sign(message))


def verify_signature(public_key_b64: str, signature_b64: str, message: bytes) -> None:
    key = load_ed25519_public_key(public_key_b64)
    signature = _b64decode(signature_b64)
    if len(signature) != 64:
        raise PairingCryptoError("Ed25519 signature must be 64 bytes")
    try:
        key.verify(signature, message)
    except InvalidSignature as exc:
        raise PairingCryptoError("signature verification failed") from exc


def _derive_key(shared: bytes, ephemeral_raw: bytes, recipient_raw: bytes) -> bytes:
    if hmac.compare_digest(shared, _ZERO_SHARED_SECRET):
        raise PairingCryptoError("degenerate X25519 shared secret")
    return HKDF(
        algorithm=hashes.SHA256(),
        length=32,
        salt=ephemeral_raw + recipient_raw,
        info=_HKDF_INFO,
    ).derive(shared)


def _raw(key: X25519PublicKey) -> bytes:
    return key.public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)


def seal(recipient_box_public_key_b64: str, plaintext: bytes, associated_data: bytes) -> SealedEnvelope:
    recipient = load_x25519_public_key(recipient_box_public_key_b64)
    ephemeral = X25519PrivateKey.generate()
    ephemeral_raw = _raw(ephemeral.public_key())
    key = _derive_key(ephemeral.exchange(recipient), ephemeral_raw, _raw(recipient))
    nonce = os.urandom(12)
    ciphertext = AESGCM(key).encrypt(nonce, plaintext, associated_data)
    return SealedEnvelope(
        ephemeral_public_key=encode_public_key(ephemeral.public_key()),
        nonce=_b64encode(nonce),
        ciphertext=_b64encode(ciphertext),
    )


def open_sealed(recipient_private_key: X25519PrivateKey, envelope: SealedEnvelope, associated_data: bytes) -> bytes:
    ephemeral = load_x25519_public_key(envelope.ephemeral_public_key)
    nonce = _b64decode(envelope.nonce)
    if len(nonce) != 12:
        raise PairingCryptoError("nonce must be 12 bytes")
    try:
        shared = recipient_private_key.exchange(ephemeral)
    except ValueError as exc:
        raise PairingCryptoError("invalid ephemeral key") from exc
    key = _derive_key(shared, _raw(ephemeral), _raw(recipient_private_key.public_key()))
    try:
        return AESGCM(key).decrypt(nonce, _b64decode(envelope.ciphertext), associated_data)
    except InvalidTag as exc:
        raise PairingCryptoError("sealed envelope failed authentication") from exc
