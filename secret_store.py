"""
secret_store.py
────────────────────────────────────────────────────────────────────────────
Encryption at rest for credentials the bot must keep (the Steam refresh token
used for automatic Rust+ token renewal), plus private file writes.

Key: BOT_SECRET_KEY in the environment (.env), 32 random bytes as base64:
    openssl rand -base64 32
Without it, a key is generated once into ./secret.key (permissions 600). That
still protects a stray copy of users.json, but anyone who can read the whole
state folder gets both - so prefer BOT_SECRET_KEY in .env.

Encryption: XSalsa20-Poly1305 (PyNaCl SecretBox, already a dependency for voice).
"""

import base64
import binascii
import logging
import os
from pathlib import Path
from typing import Optional

log = logging.getLogger("SecretStore")

KEY_ENV = "BOT_SECRET_KEY"
KEY_FILE = Path("secret.key")
PREFIX = "enc:v1:"


class SecretError(Exception):
    """Encryption unavailable or decryption failed (wrong / changed key)."""


def write_private(path: Path, text: str) -> None:
    """Atomically write a file that only the owner can read (0600 on Linux)."""
    path = Path(path)
    tmp = path.with_name(path.name + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    _chmod_private(tmp)
    os.replace(tmp, path)


def _chmod_private(path: Path) -> None:
    if os.name == "posix":
        try:
            os.chmod(path, 0o600)
        except OSError as e:
            log.debug("chmod 600 %s failed: %s", path, e)


def harden_permissions(*paths) -> None:
    """chmod 600 the given files if they exist (no-op on Windows)."""
    for p in paths:
        p = Path(p)
        if p.is_file():
            _chmod_private(p)


def _decode_key(raw: str) -> bytes:
    raw = raw.strip()
    padded = raw + "=" * (-len(raw) % 4)
    candidates = (lambda: base64.b64decode(padded, validate=True),
                  lambda: base64.urlsafe_b64decode(padded),
                  lambda: bytes.fromhex(raw))
    for decode in candidates:
        try:
            key = decode()
        except (binascii.Error, ValueError):
            continue
        if len(key) == 32:
            return key
    raise SecretError(f"{KEY_ENV} must be 32 bytes as base64 (e.g. `openssl rand -base64 32`).")


_key_cache: Optional[bytes] = None
_key_source = ""


def _get_key() -> bytes:
    global _key_cache, _key_source
    if _key_cache:
        return _key_cache
    env = os.getenv(KEY_ENV, "").strip()
    if env:
        _key_cache, _key_source = _decode_key(env), KEY_ENV
        return _key_cache
    if KEY_FILE.is_file():
        _key_cache = _decode_key(KEY_FILE.read_text(encoding="utf-8"))
        _key_source = str(KEY_FILE)
        _chmod_private(KEY_FILE)
        return _key_cache
    key = os.urandom(32)
    write_private(KEY_FILE, base64.b64encode(key).decode() + "\n")
    log.warning("No %s set - generated %s. For better protection move its contents into "
                ".env as %s=... and delete the file.", KEY_ENV, KEY_FILE.resolve(), KEY_ENV)
    _key_cache, _key_source = key, str(KEY_FILE)
    return key


def key_source() -> str:
    """Where the key comes from ('BOT_SECRET_KEY' or the key file), after first use."""
    return _key_source


def _box():
    try:
        import nacl.secret
    except ImportError as e:
        raise SecretError("PyNaCl is not installed (pip install PyNaCl).") from e
    return nacl.secret.SecretBox(_get_key())


def encrypt(plaintext: str) -> str:
    data = _box().encrypt(plaintext.encode("utf-8"))  # nonce + ciphertext
    return PREFIX + base64.urlsafe_b64encode(bytes(data)).decode()


def decrypt(value: str) -> str:
    if not value or not value.startswith(PREFIX):
        raise SecretError("Not an encrypted value.")
    box = _box()
    import nacl.exceptions
    try:
        raw = base64.urlsafe_b64decode(value[len(PREFIX):])
        return box.decrypt(raw).decode("utf-8")
    except (nacl.exceptions.CryptoError, binascii.Error, ValueError) as e:
        raise SecretError("Could not decrypt - was BOT_SECRET_KEY / secret.key changed?") from e


def _reset_for_tests():
    global _key_cache, _key_source
    _key_cache, _key_source = None, ""
