"""Encryption of secrets stored in the database (Telegram api_hash, sessions, bot tokens).

The only place that imports `cryptography` (Fernet). The key material is SECRETS_KEY if set,
otherwise it is derived from POSTGRES_PASSWORD. Changing either one makes the stored secrets
unreadable: they have to be entered again. Exception texts never contain secret values.
"""

import base64
import hashlib
import hmac

from cryptography.fernet import Fernet, InvalidToken

from core.config import Settings, get_settings

_DERIVE_LABEL = b"geo-analytics/secrets"


class SecretUnreadable(Exception):
    """A stored secret cannot be decrypted (wrong or missing key, damaged data)."""

    def __init__(self) -> None:
        super().__init__(
            "Секрет не читается: ключ шифрования изменился или данные повреждены — "
            "введите его заново."
        )


class SecretsKeyMissing(RuntimeError):
    """There is no key material: neither SECRETS_KEY nor POSTGRES_PASSWORD is set."""

    def __init__(self) -> None:
        super().__init__(
            "Не задан ключ шифрования секретов: укажите SECRETS_KEY (или POSTGRES_PASSWORD) в .env."
        )


def _key_material(settings: Settings) -> str:
    if settings.secrets_key is not None:
        explicit = settings.secrets_key.get_secret_value()
        if explicit:
            return explicit
    if settings.postgres_password is not None:
        base = settings.postgres_password.get_secret_value()
        if base:
            return hmac.new(base.encode(), _DERIVE_LABEL, hashlib.sha256).hexdigest()
    raise SecretsKeyMissing()


def _fernet(settings: Settings | None) -> Fernet:
    material = _key_material(settings if settings is not None else get_settings())
    key = base64.urlsafe_b64encode(hashlib.sha256(material.encode()).digest())
    return Fernet(key)


def encrypt(value: str, settings: Settings | None = None) -> str:
    """Encrypt a string; raises SecretsKeyMissing if there is no key."""
    return _fernet(settings).encrypt(value.encode()).decode()


def decrypt(token: str, settings: Settings | None = None) -> str:
    """Decrypt a string made by `encrypt`; any failure (including no key) is SecretUnreadable."""
    try:
        fernet = _fernet(settings)
    except SecretsKeyMissing as exc:
        raise SecretUnreadable() from exc
    try:
        return fernet.decrypt(token.encode()).decode()
    except (InvalidToken, ValueError, UnicodeError):
        # Not chained on purpose: the original context is not needed and must not carry data.
        raise SecretUnreadable() from None
