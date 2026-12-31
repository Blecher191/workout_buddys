"""Registration, email confirmation and sign-in.

These routes are public. For a well-formed request, the status, body and limits must be the same
whether or not the email address has an account. Registration and resending answer before anything
is looked up, and the outcome reaches the user only by email.

Calling Supabase Auth directly still reveals whether an address has an account. See
docs/accounts.md and issue #22.
"""

import asyncio
import hashlib
import logging
import re
import secrets
import time
from dataclasses import dataclass, field
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import AfterValidator, BaseModel, ConfigDict, SecretStr

from app.limits import Jobs, Throttle
from app.supabase import InvalidToken, Supabase, SupabaseUnavailable, User

LOG = logging.getLogger("app.auth")

router = APIRouter(prefix="/auth", tags=["auth"])


@dataclass
class Accounts:
    """What the account routes share for the lifetime of the application."""

    supabase: Supabase
    login_min_seconds: float
    jobs: Jobs = field(default_factory=Jobs)
    # Registration and resending both lead to an email, so they share limits.
    email_by_client: Throttle = field(default_factory=lambda: Throttle(20, 3600))
    email_by_address: Throttle = field(default_factory=lambda: Throttle(5, 3600))
    login_by_client: Throttle = field(default_factory=lambda: Throttle(60, 300))
    # Per client as well, so that nobody can lock another person out of their account.
    login_by_address: Throttle = field(default_factory=lambda: Throttle(10, 300))


def unavailable() -> HTTPException:
    return HTTPException(503, "The service is temporarily unavailable. Try again later.")


def get_accounts(request: Request) -> Accounts:
    accounts = getattr(request.app.state, "accounts", None)
    if accounts is None:
        raise unavailable()
    return accounts


AccountsDep = Annotated[Accounts, Depends(get_accounts)]
_bearer = HTTPBearer(auto_error=False, description="Access token from /auth/login")


async def current_user(
    accounts: AccountsDep,
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(_bearer)],
) -> User:
    try:
        if credentials is None:
            raise InvalidToken("missing")
        return await accounts.supabase.verify(credentials.credentials)
    except InvalidToken:
        raise HTTPException(
            401, "Sign in to continue.", headers={"WWW-Authenticate": "Bearer"}
        ) from None


CurrentUser = Annotated[User, Depends(current_user)]


def _email(value: str) -> str:
    value = value.strip().lower()
    if len(value) > 254 or not re.fullmatch(r"[^\s@]+@[^\s@]+\.[^\s@]+", value):
        raise ValueError("enter a valid email address")
    return value


def _new_password(value: SecretStr) -> SecretStr:
    # Auth hashes with bcrypt, which cannot use more than 72 bytes.
    password = value.get_secret_value()
    if len(password) < 8 or len(password.encode()) > 72:
        raise ValueError("use at least 8 characters and at most 72 bytes")
    return value


def _short_secret(value: SecretStr) -> SecretStr:
    if not 1 <= len(value.get_secret_value()) <= 200:
        raise ValueError("must be between 1 and 200 characters")
    return value


Email = Annotated[str, AfterValidator(_email)]
ShortSecret = Annotated[SecretStr, AfterValidator(_short_secret)]


class Body(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Registration(Body):
    email: Email
    password: Annotated[SecretStr, AfterValidator(_new_password)]
    invitation: ShortSecret


class ResendConfirmation(Body):
    email: Email


class Login(Body):
    email: Email
    password: ShortSecret


class Accepted(BaseModel):
    detail: str


class AccessToken(BaseModel):
    access_token: str
    token_type: Literal["bearer"] = "bearer"
    expires_in: int


ACCEPTED = Accepted(
    detail="If the details are valid, a confirmation email is on its way. If nothing arrives, "
    "check the invitation or ask for a new one."
)


def _limit(*checks: tuple[Throttle, str]) -> None:
    # Count against every limit, so that being over one does not hide use of another.
    waits = [wait for throttle, key in checks if (wait := throttle.retry_after(key))]
    if waits:
        raise HTTPException(
            429, "Too many attempts. Try again later.", headers={"Retry-After": str(max(waits))}
        )


def _client(request: Request) -> str:
    return request.client.host if request.client else "unknown"


def _accept(request: Request, accounts: Accounts, email: str) -> None:
    client = _client(request)
    _limit((accounts.email_by_client, client), (accounts.email_by_address, email))
    if accounts.jobs.full:
        raise unavailable()


@router.post("/register", status_code=202)
async def register(body: Registration, request: Request, accounts: AccountsDep) -> Accepted:
    """Create an account with an invitation. Always gives the same answer."""
    _accept(request, accounts, body.email)
    accounts.jobs.start(_register(accounts.supabase, body))
    return ACCEPTED


@router.post("/resend-confirmation", status_code=202)
async def resend_confirmation(
    body: ResendConfirmation, request: Request, accounts: AccountsDep
) -> Accepted:
    """Send the confirmation email again. Always gives the same answer."""
    _accept(request, accounts, body.email)
    accounts.jobs.start(_resend(accounts.supabase, body.email))
    return ACCEPTED


@router.post("/login")
async def login(body: Login, request: Request, accounts: AccountsDep) -> AccessToken:
    client = _client(request)
    _limit(
        (accounts.login_by_client, client),
        (accounts.login_by_address, f"{client} {body.email}"),
    )
    started = time.monotonic()
    try:
        return await _login(accounts.supabase, body)
    finally:
        await asyncio.sleep(started + accounts.login_min_seconds - time.monotonic())


def _digest(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


# Outcomes are logged as fixed codes: never an address, password, ticket or invitation.


async def _register(supabase: Supabase, body: Registration) -> None:
    ticket = secrets.token_urlsafe(32)
    try:
        issued = await supabase.request(
            "POST",
            "/rest/v1/rpc/issue_admission_ticket",
            json={
                "p_email": body.email,
                # Only digests leave this process. The invitation itself is never sent on.
                "p_secret_digest": _digest(body.invitation.get_secret_value()),
                "p_ticket_digest": _digest(ticket),
            },
        )
        if issued.status_code != 200:
            LOG.error("registration: ticket_error status=%d", issued.status_code)
            return
        if issued.json() != "issued":
            rejections = {"unavailable": "invitation_rejected", "full": "capacity_rejected"}
            LOG.info("registration: %s", rejections.get(issued.json(), "ticket_rejected"))
            return
        created = await supabase.request(
            "POST",
            "/auth/v1/signup",
            json={
                "email": body.email,
                "password": body.password.get_secret_value(),
                "data": {"admission_ticket": ticket},
            },
        )
    except SupabaseUnavailable as error:
        LOG.error("registration: provider_unavailable (%s)", error)
        return
    if created.status_code == 200:
        LOG.info("registration: accepted")
    else:
        # Auth hides the reason. A late admission rejection has WB001 (full) or WB002 (ticket) in
        # the database log at this time; anything else there is a real failure.
        LOG.warning("registration: signup_failed status=%d", created.status_code)


async def _resend(supabase: Supabase, email: str) -> None:
    try:
        response = await supabase.request(
            "POST", "/auth/v1/resend", json={"type": "signup", "email": email}
        )
    except SupabaseUnavailable as error:
        LOG.error("resend: provider_unavailable (%s)", error)
        return
    if response.status_code == 200:
        LOG.info("resend: accepted")
    else:
        LOG.warning("resend: failed status=%d", response.status_code)


async def _login(supabase: Supabase, body: Login) -> AccessToken:
    try:
        response = await supabase.request(
            "POST",
            "/auth/v1/token",
            params={"grant_type": "password"},
            json={"email": body.email, "password": body.password.get_secret_value()},
        )
    except SupabaseUnavailable as error:
        LOG.error("login: provider_unavailable (%s)", error)
        raise unavailable() from None
    if response.status_code == 200:
        session = response.json()
        return AccessToken(access_token=session["access_token"], expires_in=session["expires_in"])
    if response.status_code == 400:
        # Wrong password, unknown address, unconfirmed or banned account.
        LOG.info("login: rejected")
        raise HTTPException(
            401, "Sign-in failed. Check the email and password, and that the email is confirmed."
        )
    LOG.error("login: provider_error status=%d", response.status_code)
    raise unavailable()
