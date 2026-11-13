import pytest

from core import secrets_box
from core.config import Settings
from core.secrets_box import SecretsKeyMissing, SecretUnreadable, decrypt, encrypt


def _settings(**overrides) -> Settings:
    """Settings built only from explicit values (the environment must not leak in)."""
    values = {
        "database_url": "postgresql+psycopg://owner:owner-pw@dbhost:5433/geo_db",
        "postgres_password": None,
        "secrets_key": None,
    }
    values.update(overrides)
    return Settings(**values)


def test_roundtrip_with_secrets_key():
    s = _settings(secrets_key="any key string")
    assert decrypt(encrypt("тайна-123", s), s) == "тайна-123"


def test_roundtrip_with_postgres_password():
    s = _settings(postgres_password="pg-one")
    assert decrypt(encrypt("hash", s), s) == "hash"


def test_ciphertext_does_not_contain_value():
    s = _settings(secrets_key="k")
    token = encrypt("super-secret-value", s)
    assert "super-secret-value" not in token


def test_derivation_from_postgres_password_is_deterministic():
    token = encrypt("v", _settings(postgres_password="pg-one"))
    # A separate Settings object with the same password reads it.
    assert decrypt(token, _settings(postgres_password="pg-one")) == "v"
    with pytest.raises(SecretUnreadable):
        decrypt(token, _settings(postgres_password="pg-two"))


def test_secrets_key_takes_priority_over_postgres_password():
    both = _settings(secrets_key="explicit", postgres_password="pg-one")
    token = encrypt("v", both)
    assert decrypt(token, _settings(secrets_key="explicit")) == "v"
    with pytest.raises(SecretUnreadable):
        decrypt(token, _settings(postgres_password="pg-one"))


def test_empty_secrets_key_falls_back_to_postgres_password():
    token = encrypt("v", _settings(secrets_key="", postgres_password="pg-one"))
    assert decrypt(token, _settings(postgres_password="pg-one")) == "v"


def test_foreign_key_is_unreadable():
    token = encrypt("v", _settings(secrets_key="one"))
    with pytest.raises(SecretUnreadable):
        decrypt(token, _settings(secrets_key="two"))


@pytest.mark.parametrize("garbage", ["", "not-a-token", "gAAAAA", "ключ", "!!!@@@"])
def test_garbage_is_unreadable(garbage):
    with pytest.raises(SecretUnreadable):
        decrypt(garbage, _settings(secrets_key="one"))


def test_no_key_encrypt_raises_key_missing():
    with pytest.raises(SecretsKeyMissing):
        encrypt("v", _settings())


def test_no_key_decrypt_raises_unreadable():
    token = encrypt("v", _settings(secrets_key="one"))
    with pytest.raises(SecretUnreadable):
        decrypt(token, _settings())


def test_exception_texts_do_not_contain_value():
    secret = "very-secret-value"
    token = encrypt(secret, _settings(secrets_key="one"))
    with pytest.raises(SecretUnreadable) as err:
        decrypt(token, _settings(secrets_key="two"))
    assert secret not in str(err.value)
    assert token not in str(err.value)
    with pytest.raises(SecretUnreadable) as err:
        decrypt(secret, _settings(secrets_key="two"))
    assert secret not in str(err.value)
    assert err.value.__cause__ is None
    with pytest.raises(SecretsKeyMissing) as err:
        encrypt(secret, _settings())
    assert secret not in str(err.value)


def test_default_settings_come_from_get_settings(monkeypatch):
    s = _settings(secrets_key="from-get-settings")
    monkeypatch.setattr(secrets_box, "get_settings", lambda: s)
    assert decrypt(encrypt("v")) == "v"


def test_fallback_key_in_use_only_when_derived_from_postgres_password():
    assert secrets_box.fallback_key_in_use(_settings(postgres_password="pg-one")) is True
    assert (
        secrets_box.fallback_key_in_use(_settings(secrets_key="", postgres_password="pg")) is True
    )
    assert secrets_box.fallback_key_in_use(_settings(secrets_key="explicit")) is False
    both = _settings(secrets_key="explicit", postgres_password="pg-one")
    assert secrets_box.fallback_key_in_use(both) is False


def test_fallback_key_not_in_use_without_any_key_material():
    assert secrets_box.fallback_key_in_use(_settings()) is False
    assert secrets_box.fallback_key_in_use(_settings(secrets_key="", postgres_password="")) is False
