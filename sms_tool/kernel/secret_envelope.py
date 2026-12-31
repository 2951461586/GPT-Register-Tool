"""Host-local sealed envelope for crash-recovery records.

Crash-recovery records carry session material (access token, session cookie,
TOTP secret). They used to be written as plain JSON. This module seals them with
a host-local key (``config_dir()/envelope.key``, created 0600) using PyNaCl's
``SecretBox`` and a versioned ``sealed:v1:`` prefix, so:

* a record written before sealing (no prefix) still parses — the reader accepts
  both shapes;
* the key never leaves the host and never enters the record;
* when PyNaCl is not installed the callers keep storing plain JSON (the doctor
  already reports ``pynacl`` as an optional dependency) instead of breaking
  registration.

The envelope is deliberately not a substitute for file permissions: it protects
a copied database/file, not a compromised host.
"""

from __future__ import annotations

import base64
import json
import os
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from .paths import config_dir

ENVELOPE_PREFIX = "sealed:v1:"
KEY_FILENAME = "envelope.key"
_KEY_BYTES = 32


class SecretEnvelopeError(RuntimeError):
    """The envelope could not be opened (wrong key, corrupt token, missing crypto)."""


def _secret_box() -> Any:
    try:
        from nacl.secret import SecretBox
    except ImportError:
        return None
    return SecretBox


def _crypto_error() -> type[BaseException]:
    """``nacl.exceptions.CryptoError`` when PyNaCl is present, else ``ValueError``."""
    try:
        from nacl.exceptions import CryptoError
    except ImportError:
        return ValueError
    return CryptoError


def available() -> bool:
    """True when sealing is possible on this machine (PyNaCl installed)."""
    return _secret_box() is not None


def key_path() -> Path:
    return config_dir() / KEY_FILENAME


def _load_key(*, create: bool = True) -> bytes:
    path = key_path()
    try:
        raw = path.read_bytes()
        if len(raw) >= _KEY_BYTES:
            return raw[:_KEY_BYTES]
    except OSError:
        pass
    if not create:
        raise SecretEnvelopeError("envelope key is missing")
    key = os.urandom(_KEY_BYTES)
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        # Another process won the race: read what it wrote.
        return _load_key(create=False)
    with os.fdopen(fd, "wb") as handle:
        handle.write(key)
    return key


def is_sealed(text: Any) -> bool:
    return isinstance(text, str) and text.startswith(ENVELOPE_PREFIX)


def seal(value: Mapping[str, Any]) -> str:
    """Seal a mapping into ``sealed:v1:<base64>``."""
    box_cls = _secret_box()
    if box_cls is None:
        raise SecretEnvelopeError("pynacl is not installed")
    body = json.dumps(dict(value), ensure_ascii=False, separators=(",", ":"), default=str).encode("utf-8")
    token = base64.b64encode(box_cls(_load_key()).encrypt(body)).decode("ascii")
    return f"{ENVELOPE_PREFIX}{token}"


def open_sealed(text: str) -> dict[str, Any]:
    """Open a sealed envelope; raises :class:`SecretEnvelopeError` on any failure."""
    box_cls = _secret_box()
    if box_cls is None:
        raise SecretEnvelopeError("pynacl is not installed")
    if not is_sealed(text):
        raise SecretEnvelopeError("not a sealed envelope")
    raw = text[len(ENVELOPE_PREFIX) :]
    try:
        ciphertext = base64.b64decode(raw.encode("ascii"), validate=True)
        plain = box_cls(_load_key(create=False)).decrypt(ciphertext)
    except (ValueError, TypeError, _crypto_error()) as exc:
        raise SecretEnvelopeError("envelope could not be opened") from exc
    try:
        parsed = json.loads(plain.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise SecretEnvelopeError("envelope payload is not JSON") from exc
    if not isinstance(parsed, dict):
        raise SecretEnvelopeError("envelope payload is not an object")
    return parsed


__all__ = [
    "ENVELOPE_PREFIX",
    "KEY_FILENAME",
    "SecretEnvelopeError",
    "available",
    "is_sealed",
    "key_path",
    "open_sealed",
    "seal",
]
