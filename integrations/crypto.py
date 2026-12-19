"""Encryption for tokens Chiefly keeps (Google, later LinkedIn): Fernet, key from .env.

A refresh token is a long-lived key to the owner's account, so the database only
ever holds it encrypted (`connections.encrypted_refresh_token`). The key lives only
in TOKEN_ENCRYPTION_KEY, so a copy of the database alone is useless.

Fernet (from the `cryptography` package) is AES encryption with a built-in tamper
check: a changed ciphertext, or the wrong key, fails loudly instead of decrypting to
garbage.
"""

from cryptography.fernet import Fernet, InvalidToken

from core.settings import get_settings


class TokenKeyError(RuntimeError):
    """TOKEN_ENCRYPTION_KEY is missing or wrong. The message says how to fix it."""


def new_key() -> str:
    """A fresh random key, in the format TOKEN_ENCRYPTION_KEY expects."""
    return Fernet.generate_key().decode()


def _fernet(key: str | None = None) -> Fernet:
    if key is None:
        secret = get_settings().token_encryption_key
        if secret is None:
            raise TokenKeyError(
                "TOKEN_ENCRYPTION_KEY is not set in .env. Run: uv run python -m core.make_secrets"
            )
        key = secret.get_secret_value()
    try:
        return Fernet(key.encode())
    except ValueError:
        raise TokenKeyError(
            "TOKEN_ENCRYPTION_KEY in .env is not a valid key. Empty that line and run: "
            "uv run python -m core.make_secrets"
        ) from None


def encrypt(plain: str, *, key: str | None = None) -> str:
    """Encrypt a token for the database."""
    return _fernet(key).encrypt(plain.encode()).decode()


def decrypt(ciphertext: str, *, key: str | None = None) -> str:
    """Decrypt a stored token. Raises TokenKeyError if the key doesn't match."""
    try:
        return _fernet(key).decrypt(ciphertext.encode()).decode()
    except InvalidToken:
        raise TokenKeyError(
            "A stored token can't be decrypted: TOKEN_ENCRYPTION_KEY changed since it was "
            "saved. Connect Google again from the dashboard."
        ) from None
