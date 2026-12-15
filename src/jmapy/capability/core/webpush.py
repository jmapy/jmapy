# Copyright (c) 2026 Nathan Zilora
# SPDX-License-Identifier: MIT

"""
Web Push encryption (RFC 8291) and VAPID (RFC 8292), as a JMAP server uses them.

The server encrypts what it pushes to a push subscription with keys to the
subscription's P-256 public key and authentication secret, in the aes128gcm
content coding (RFC 8188). Keys are given here as their octets: PushKeys, in
jmapy.capability.core.push, holds them as text to store. A server with VAPID
(RFC 9749) signs each push too, which verify_vapid checks.

This module needs the cryptography package, which jmapy's crypto extra installs:
jmapy[crypto].
"""

import base64
import binascii
import hashlib
import hmac
import json
import time
from collections.abc import Collection
from typing import cast

try:
    from cryptography.exceptions import InvalidSignature, InvalidTag
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.hazmat.primitives.asymmetric.utils import encode_dss_signature
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat
except ImportError as error:
    msg = (
        "Encrypted push needs the cryptography package, which jmapy's crypto extra "
        "installs: install jmapy[crypto]"
    )
    raise ImportError(msg) from error

from jmapy.errors import JMAPYPushError

PRIVATE_KEY_SIZE = 32
"""The octets of a P-256 private key, its secret number."""
AUTH_SIZE = 16
"""The octets of an authentication secret (RFC 8291, section 3.2)."""

_CURVE = ec.SECP256R1()
_HEADER_SIZE = 21
"""The octets of the aes128gcm header up to its key id: salt, rs and idlen."""
_MIN_RECORD_SIZE = 18
"""The smallest record size: a 16-octet tag, a delimiter and an octet of data."""
_VAPID_LIFETIME = 24 * 60 * 60
"""The furthest ahead a VAPID token may expire, in seconds (RFC 8292, section 2)."""
_SIGNATURE_SIZE = 64
"""The octets of an ES256 signature: r and s, of 32 each (RFC 7518, section 3.4)."""


def generate_private_key() -> bytes:
    """Return a new P-256 private key."""
    key = ec.generate_private_key(_CURVE)
    return key.private_numbers().private_value.to_bytes(PRIVATE_KEY_SIZE)


def public_key(private_key: bytes) -> bytes:
    """Return the public key of `private_key`, as an uncompressed point."""
    return _public_bytes(_private(private_key))


def decrypt(private_key: bytes, auth: bytes, body: bytes) -> bytes:
    """
    Decrypt `body`, a push encrypted to the public key of `private_key` and `auth`.

    Raise JMAPYPushError if it is not one: if it is malformed, was changed on the
    way, or was encrypted to other keys.
    """
    salt, record_size, sender, records = _header(body)
    receiver = _private(private_key)
    try:
        sender_key = ec.EllipticCurvePublicKey.from_encoded_point(_CURVE, sender)
    except ValueError:
        msg = "The push names no P-256 public key of its sender as its key id"
        raise JMAPYPushError(msg) from None
    # The keying material of RFC 8291, section 3.4: the shared secret, with the
    # authentication secret and both public keys mixed in.
    secret = receiver.exchange(ec.ECDH(), sender_key)
    key_info = b"WebPush: info\x00" + _public_bytes(receiver) + sender
    ikm = _expand(_extract(auth, secret), key_info, 32)
    return _decode(ikm, salt, record_size, records)


def _private(private_key: bytes) -> ec.EllipticCurvePrivateKey:
    return ec.derive_private_key(int.from_bytes(private_key), _CURVE)


def _public_bytes(key: ec.EllipticCurvePrivateKey) -> bytes:
    return key.public_key().public_bytes(Encoding.X962, PublicFormat.UncompressedPoint)


def _extract(salt: bytes, ikm: bytes) -> bytes:
    """Give HKDF-Extract with SHA-256 (RFC 5869)."""
    return hmac.digest(salt, ikm, hashlib.sha256)


def _expand(prk: bytes, info: bytes, length: int) -> bytes:
    """Give HKDF-Expand with SHA-256 (RFC 5869), of at most 32 octets."""
    return hmac.digest(prk, info + b"\x01", hashlib.sha256)[:length]


def _header(body: bytes) -> tuple[bytes, int, bytes, bytes]:
    """
    Split aes128gcm content into its salt, record size, key id and records.

    RFC 8188, section 2.1; in a push, the key id is the sender's public key.
    """
    # The second test reads idlen, which the first makes sure is there.
    if len(body) < _HEADER_SIZE or len(body) < _HEADER_SIZE + body[_HEADER_SIZE - 1]:
        msg = "The push is too short to be encrypted content (RFC 8188)"
        raise JMAPYPushError(msg)
    key_end = _HEADER_SIZE + body[_HEADER_SIZE - 1]
    salt, record_size = body[:16], int.from_bytes(body[16:20])
    return salt, record_size, body[_HEADER_SIZE:key_end], body[key_end:]


def _decode(ikm: bytes, salt: bytes, record_size: int, records: bytes) -> bytes:
    """
    Decrypt the records of aes128gcm content, with the keying material `ikm`.

    RFC 8188, section 2: each record is `record_size` octets but the last, which
    may be shorter, and ends its data with a delimiter, 2 in the last and 1 in the
    others, which zeros may follow as padding.
    """
    if record_size < _MIN_RECORD_SIZE or not records:
        msg = f"The push has no records, or records of an invalid size {record_size}"
        raise JMAPYPushError(msg)
    prk = _extract(salt, ikm)
    cipher = AESGCM(_expand(prk, b"Content-Encoding: aes128gcm\x00", 16))
    nonce = int.from_bytes(_expand(prk, b"Content-Encoding: nonce\x00", 12))
    count = -(-len(records) // record_size)
    plaintext = bytearray()
    for sequence in range(count):
        record = records[sequence * record_size : (sequence + 1) * record_size]
        try:
            padded = cipher.decrypt((nonce ^ sequence).to_bytes(12), record, None)
        except InvalidTag:
            msg = "The push isn't encrypted to these keys, or was changed on the way"
            raise JMAPYPushError(msg) from None
        data = padded.rstrip(b"\x00")
        # A message cut short at a record's end ends with the delimiter 1.
        if data[-1:] != (b"\x02" if sequence == count - 1 else b"\x01"):
            msg = "The push is cut short, or padded wrongly (RFC 8188, section 2)"
            raise JMAPYPushError(msg)
        plaintext += data[:-1]
    return bytes(plaintext)


def verify_vapid(
    authorization: str, keys: Collection[bytes], audience: str, leeway: float
) -> bytes:
    """
    Check the VAPID `authorization` of a push to the origin `audience` (RFC 8292).

    It must be signed by one of `keys`, uncompressed P-256 public keys, which this
    returns, and expire in the next 24 hours, give or take `leeway` seconds.
    Raise JMAPYPushError if it isn't, or isn't VAPID at all.
    """
    token, signer = _vapid_parameters(authorization)
    if signer not in keys:
        msg = "The push is signed by a key other than those given"
        raise JMAPYPushError(msg)
    parts = token.split(".")
    # A JWS: its header, its claims and its signature.
    if len(parts) != 3:
        msg = "The push's VAPID token isn't a JWT"
        raise JMAPYPushError(msg)
    header, claims = _json_part(parts[0]), _json_part(parts[1])
    if header.get("alg") != "ES256":
        msg = f"The push's VAPID token isn't signed with ES256: {header.get('alg')!r}"
        raise JMAPYPushError(msg)
    _check_signature(signer, f"{parts[0]}.{parts[1]}".encode(), _octets(parts[2]))
    if claims.get("aud") != audience:
        msg = f"The push's VAPID token is for {claims.get('aud')!r}, not {audience}"
        raise JMAPYPushError(msg)
    expires = claims.get("exp")
    now = time.time()
    if not isinstance(expires, int | float) or isinstance(expires, bool):
        msg = "The push's VAPID token has no expiry"
        raise JMAPYPushError(msg)
    if expires <= now - leeway:
        msg = "The push's VAPID token has expired"
        raise JMAPYPushError(msg)
    if expires > now + _VAPID_LIFETIME + leeway:
        msg = "The push's VAPID token expires more than 24 hours from now"
        raise JMAPYPushError(msg)
    return signer


def _vapid_parameters(authorization: str) -> tuple[str, bytes]:
    """Return the token (t) and the public key (k) of a VAPID Authorization header."""
    scheme, _, rest = authorization.strip().partition(" ")
    parameters: dict[str, str] = {}
    for part in rest.split(","):
        name, equals, value = part.partition("=")
        if equals:
            # Unknown ones are ignored (RFC 8292, section 3).
            parameters[name.strip().lower()] = value.strip().strip('"')
    token, key = parameters.get("t"), parameters.get("k")
    if scheme.lower() != "vapid" or not token or not key:
        msg = "The push isn't signed with VAPID: its Authorization has no t and k"
        raise JMAPYPushError(msg)
    return token, _octets(key)


def _octets(text: str) -> bytes:
    """Decode base64url, with its padding or without."""
    try:
        return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))
    except (binascii.Error, ValueError):
        msg = "The push's VAPID Authorization isn't base64url"
        raise JMAPYPushError(msg) from None


def _json_part(text: str) -> dict[str, object]:
    """Read a part of a JWT: a JSON object, in base64url."""
    try:
        value = cast("object", json.loads(_octets(text)))
    except ValueError:
        value = None
    if not isinstance(value, dict):
        msg = "The push's VAPID token isn't a JWT"
        raise JMAPYPushError(msg)
    return cast("dict[str, object]", value)


def _check_signature(signer: bytes, signed: bytes, signature: bytes) -> None:
    """Check `signature`, ES256's r and s, of `signed` by the public key `signer`."""
    try:
        key = ec.EllipticCurvePublicKey.from_encoded_point(_CURVE, signer)
    except ValueError:
        msg = "The push's VAPID key isn't a P-256 public key"
        raise JMAPYPushError(msg) from None
    if len(signature) != _SIGNATURE_SIZE:
        msg = "The push's VAPID signature isn't an ES256 signature"
        raise JMAPYPushError(msg)
    half = _SIGNATURE_SIZE // 2
    der = encode_dss_signature(
        int.from_bytes(signature[:half]), int.from_bytes(signature[half:])
    )
    try:
        key.verify(der, signed, ec.ECDSA(hashes.SHA256()))
    except InvalidSignature:
        msg = "The push's VAPID signature is wrong: it was changed, or forged"
        raise JMAPYPushError(msg) from None
