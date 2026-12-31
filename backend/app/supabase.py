"""The Supabase Auth and Data APIs, called with the public key or the user's own token.

Nothing here can bypass row-level security, and there is no privileged credential to leak.
"""

import asyncio
import logging
import time
import uuid
from dataclasses import dataclass, field

import httpx2
import jwt

from app.config import Settings

LOG = logging.getLogger("app.supabase")

# Asymmetric algorithms only. Accepting HS256 would mean holding a key that can mint tokens.
_ALGORITHMS = ["ES256", "RS256"]
_KEYS_MAX_AGE = 600
_KEYS_MIN_INTERVAL = 10


class InvalidToken(Exception):
    """The access token is missing, malformed, expired or not issued for signed-in users."""


class SupabaseUnavailable(Exception):
    """Supabase could not be reached or failed. Not caused by what the user sent."""


@dataclass(frozen=True)
class User:
    id: str
    access_token: str = field(repr=False)


class Supabase:
    def __init__(self, settings: Settings, transport: httpx2.AsyncBaseTransport | None = None):
        self._issuer = f"{settings.supabase_url}/auth/v1"
        self._http = httpx2.AsyncClient(
            base_url=settings.supabase_url,
            headers={"apikey": settings.supabase_publishable_key.get_secret_value()},
            timeout=10,
            # Credentials pass through here, so ignore proxy settings inherited from the shell.
            trust_env=False,
            transport=transport,
        )
        self._keys: dict[str, jwt.PyJWK] = {}
        self._keys_fetched_at = float("-inf")
        self._keys_lock = asyncio.Lock()

    async def close(self) -> None:
        await self._http.aclose()

    async def request(
        self,
        method: str,
        path: str,
        *,
        user: User | None = None,
        json: object = None,
        params: dict[str, str] | None = None,
        prefer: str | None = None,
    ) -> httpx2.Response:
        headers = {}
        if user:
            headers["Authorization"] = f"Bearer {user.access_token}"
        if prefer:
            headers["Prefer"] = prefer
        try:
            response = await self._http.request(
                method, path, json=json, params=params, headers=headers
            )
        except httpx2.HTTPError as error:
            # The type only: messages can contain addresses.
            raise SupabaseUnavailable(type(error).__name__) from None
        return response

    async def verify(self, token: str) -> User:
        """Check an access token's signature, issuer, audience, lifetime and role."""
        try:
            key = await self._signing_key(jwt.get_unverified_header(token).get("kid"))
            claims = jwt.decode(
                token,
                key,
                algorithms=_ALGORITHMS,
                issuer=self._issuer,
                audience="authenticated",
                options={"require": ["exp", "iss", "aud", "sub"]},
            )
            user_id = str(uuid.UUID(claims["sub"]))
        except (jwt.PyJWTError, ValueError) as error:
            raise InvalidToken(type(error).__name__) from None
        if claims.get("role") != "authenticated" or claims.get("is_anonymous"):
            raise InvalidToken("role")
        return User(user_id, token)

    async def _signing_key(self, kid: object) -> jwt.PyJWK:
        if not isinstance(kid, str):
            raise InvalidToken("no key id")
        async with self._keys_lock:
            age = time.monotonic() - self._keys_fetched_at
            # An unknown id may be a new key. The interval stops made-up ids from causing a fetch
            # each time.
            if age > _KEYS_MAX_AGE or (kid not in self._keys and age > _KEYS_MIN_INTERVAL):
                self._keys = await self._fetch_keys()
                self._keys_fetched_at = time.monotonic()
        if kid not in self._keys:
            raise InvalidToken("unknown key")
        return self._keys[kid]

    async def _fetch_keys(self) -> dict[str, jwt.PyJWK]:
        response = await self.request("GET", "/auth/v1/.well-known/jwks.json")
        if response.status_code != 200:
            raise SupabaseUnavailable("signing keys")
        try:
            keys = {
                entry["kid"]: jwt.PyJWK(entry)
                for entry in response.json()["keys"]
                if entry.get("alg") in _ALGORITHMS and entry.get("kid")
            }
        except (jwt.PyJWTError, ValueError, LookupError, TypeError, AttributeError):
            # Otherwise a broken answer from Supabase would look like a bad token from the user.
            raise SupabaseUnavailable("malformed signing keys") from None
        if not keys:
            # The project still signs with a shared secret, which this service does not accept.
            LOG.error("no asymmetric signing keys are published")
            raise SupabaseUnavailable("signing keys")
        return keys
