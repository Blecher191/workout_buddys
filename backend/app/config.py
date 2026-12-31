from functools import lru_cache
from typing import Literal
from urllib.parse import urlsplit

import jwt
from pydantic import Field, SecretStr, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Runtime configuration, read from environment variables or a local .env file."""

    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    app_env: Literal["development", "test", "production"] = "development"
    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR"] = "INFO"

    # Without these two, the API starts but account routes answer 503.
    supabase_url: str = ""
    supabase_publishable_key: SecretStr = SecretStr("")

    # Every sign-in answer takes at least this long, so that timing says less about accounts.
    login_min_seconds: float = Field(default=0.5, ge=0, le=5)

    @property
    def accounts_configured(self) -> bool:
        return bool(self.supabase_url and self.supabase_publishable_key.get_secret_value())

    @model_validator(mode="after")
    def _check_supabase(self) -> "Settings":
        self.supabase_url = self.supabase_url.rstrip("/")
        if self.app_env == "production" and not self.accounts_configured:
            raise ValueError("supabase_url and supabase_publishable_key are required")
        if self.supabase_url:
            scheme = urlsplit(self.supabase_url).scheme
            if scheme != "https" and (scheme != "http" or self.app_env == "production"):
                raise ValueError("supabase_url must be an https address")
        if _is_privileged(self.supabase_publishable_key.get_secret_value()):
            raise ValueError("supabase_publishable_key must not be a secret or service_role key")
        return self


def _is_privileged(key: str) -> bool:
    """Whether the key bypasses row-level security. This service must never hold one."""
    if key.startswith("sb_secret_"):
        return True
    try:
        # Legacy keys are JWTs. Only the role is of interest, so there is no signature to check.
        claims = jwt.decode(key, options={"verify_signature": False})
    except jwt.PyJWTError:
        return False
    return claims.get("role") != "anon"


@lru_cache
def get_settings() -> Settings:
    return Settings()
