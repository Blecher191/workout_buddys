import jwt
import pytest
from pydantic import ValidationError

from app.config import Settings


def legacy_key(role):
    return jwt.encode({"role": role}, "synthetic-signing-key-of-32-bytes!", algorithm="HS256")


@pytest.mark.parametrize("key", ["sb_secret_synthetic", legacy_key("service_role")])
def test_privileged_keys_are_refused_without_repeating_them(monkeypatch, key):
    monkeypatch.setenv("SUPABASE_PUBLISHABLE_KEY", key)
    with pytest.raises(ValidationError, match="must not be a secret") as error:
        Settings()
    assert key not in str(error.value)


@pytest.mark.parametrize("key", ["sb_publishable_synthetic", legacy_key("anon")])
def test_public_keys_are_accepted(monkeypatch, key):
    monkeypatch.setenv("SUPABASE_PUBLISHABLE_KEY", key)
    assert Settings().accounts_configured


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("SUPABASE_URL", ""),
        ("SUPABASE_PUBLISHABLE_KEY", ""),
        ("SUPABASE_URL", "http://supabase.example.test"),
    ],
)
def test_production_needs_a_complete_https_configuration(monkeypatch, name, value):
    monkeypatch.setenv("APP_ENV", "production")
    monkeypatch.setenv(name, value)
    with pytest.raises(ValidationError):
        Settings()


def test_the_address_must_be_a_web_address(monkeypatch):
    monkeypatch.setenv("SUPABASE_URL", "ftp://supabase.example.test")
    with pytest.raises(ValidationError):
        Settings()
