"""Private groups, their members and invitations.

Each operation is one database function, called with the user's own token. The functions decide who
may do what and make each change in one transaction, so calling them directly gives no more access
than these routes do. See docs/groups.md.
"""

import hashlib
import logging
import re
from datetime import datetime
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, HTTPException, Response
from pydantic import AfterValidator, BaseModel, ConfigDict, Field, SecretStr, model_validator

from app.auth import AccountsDep, CurrentUser, unavailable
from app.profiles import clean_name
from app.supabase import Supabase, SupabaseUnavailable, User

LOG = logging.getLogger("app.groups")

router = APIRouter(prefix="/groups", tags=["groups"])


def _group_name(value: str) -> str:
    return clean_name(value, 100)


class Body(BaseModel):
    model_config = ConfigDict(extra="forbid")


class NewGroup(Body):
    name: Annotated[str, AfterValidator(_group_name)]
    id: UUID | None = Field(
        default=None, description="Choose one to be able to repeat the request safely."
    )


class Group(BaseModel):
    id: UUID
    name: str
    is_owner: bool


class Member(BaseModel):
    membership_id: UUID
    display_name: str | None
    is_owner: bool
    is_me: bool
    joined_at: datetime


class Transfer(Body):
    membership_id: UUID


class NewInvitation(Body):
    max_uses: int = Field(default=10, ge=1, le=100)


class CreatedInvitation(BaseModel):
    """The code and the link secret are shown once and cannot be read again."""

    id: UUID
    code: str
    link_secret: str
    max_uses: int
    expires_at: datetime


class Invitation(BaseModel):
    id: UUID
    use_count: int
    max_uses: int
    created_at: datetime
    expires_at: datetime
    revoked_at: datetime | None


class Join(Body):
    """Either the code that a person typed or the secret from an invitation link."""

    code: SecretStr | None = Field(default=None, max_length=100)
    link_secret: SecretStr | None = Field(default=None, max_length=100)

    @model_validator(mode="after")
    def _exactly_one(self) -> "Join":
        if (self.code is None) == (self.link_secret is None):
            raise ValueError("send either a code or a link secret")
        return self


class Joined(BaseModel):
    group_id: UUID


@router.get("")
async def list_groups(user: CurrentUser, accounts: AccountsDep) -> list[Group]:
    return await _call(accounts.supabase, user, "list_groups")


@router.post("", status_code=201)
async def create_group(body: NewGroup, user: CurrentUser, accounts: AccountsDep) -> Group:
    """Create a group that you own. Repeating a request with the same id returns that group."""
    arguments = {"p_name": body.name}
    if body.id:
        arguments["p_group_id"] = str(body.id)
    return await _call(accounts.supabase, user, "create_group", arguments)


@router.post("/join")
async def join_group(body: Join, user: CurrentUser, accounts: AccountsDep) -> Joined:
    """Join with an invitation. Repeating a successful request changes nothing."""
    # Only the digest leaves this process. See docs/groups.md for why the outcome is read
    # separately.
    secret = _typed_code(body.code) if body.code else body.link_secret.get_secret_value()
    digest = {"p_secret_digest": hashlib.sha256(secret.encode()).hexdigest()}
    await _call(accounts.supabase, user, "join_group", digest)
    result = await _call(accounts.supabase, user, "join_group_result", digest)
    if result is None:
        # Another attempt by the same person finished in between. Trying again is safe.
        LOG.warning("join: outcome_replaced")
        raise unavailable()
    LOG.info("join: %s", result["status"])
    if result["status"] == "throttled":
        raise HTTPException(
            429,
            "Too many attempts. Try again later.",
            headers={"Retry-After": str(int(result["retry_after"]))},
        )
    if result["status"] != "joined":
        raise HTTPException(404, "This invitation cannot be used. Ask for a new one.")
    return Joined(group_id=result["group_id"])


@router.delete("/{group_id}", status_code=204)
async def delete_group(group_id: UUID, user: CurrentUser, accounts: AccountsDep) -> None:
    """Delete a group that you own. Members keep their workouts."""
    await _call(accounts.supabase, user, "delete_group", {"p_group_id": str(group_id)})


@router.get("/{group_id}/members")
async def list_members(group_id: UUID, user: CurrentUser, accounts: AccountsDep) -> list[Member]:
    arguments = {"p_group_id": str(group_id)}
    return await _call(accounts.supabase, user, "list_group_members", arguments)


@router.delete("/{group_id}/members/me", status_code=204)
async def leave_group(group_id: UUID, user: CurrentUser, accounts: AccountsDep) -> None:
    """Leave a group. Owners must transfer or delete it first."""
    await _call(accounts.supabase, user, "leave_group", {"p_group_id": str(group_id)})


@router.delete("/{group_id}/members/{membership_id}", status_code=204)
async def remove_member(
    group_id: UUID, membership_id: UUID, user: CurrentUser, accounts: AccountsDep
) -> None:
    """Remove a member from a group that you own. They need a new invitation to return."""
    arguments = {"p_group_id": str(group_id), "p_membership_id": str(membership_id)}
    await _call(accounts.supabase, user, "remove_group_member", arguments)


@router.post("/{group_id}/transfer", status_code=204)
async def transfer_group(
    group_id: UUID, body: Transfer, user: CurrentUser, accounts: AccountsDep
) -> None:
    """Make another member the owner. You stay in the group."""
    arguments = {"p_group_id": str(group_id), "p_membership_id": str(body.membership_id)}
    await _call(accounts.supabase, user, "transfer_group", arguments)


@router.get("/{group_id}/invitations")
async def list_invitations(
    group_id: UUID, user: CurrentUser, accounts: AccountsDep
) -> list[Invitation]:
    arguments = {"p_group_id": str(group_id)}
    return await _call(accounts.supabase, user, "list_group_invitations", arguments)


@router.post("/{group_id}/invitations", status_code=201)
async def create_invitation(
    group_id: UUID,
    body: NewInvitation,
    user: CurrentUser,
    accounts: AccountsDep,
    response: Response,
) -> CreatedInvitation:
    """Create an invitation that works for seven days, by code or by link."""
    response.headers["Cache-Control"] = "no-store"
    arguments = {"p_group_id": str(group_id), "p_max_uses": body.max_uses}
    created = await _call(accounts.supabase, user, "create_group_invitation", arguments)
    code = created["code"]
    created["code"] = f"{code[:4]}-{code[4:8]}-{code[8:]}"
    return created


@router.delete("/{group_id}/invitations/{invitation_id}", status_code=204)
async def revoke_invitation(
    group_id: UUID, invitation_id: UUID, user: CurrentUser, accounts: AccountsDep
) -> None:
    """Stop an invitation, both its code and its link. People who already joined stay."""
    arguments = {"p_group_id": str(group_id), "p_invitation_id": str(invitation_id)}
    await _call(accounts.supabase, user, "revoke_group_invitation", arguments)


def _typed_code(code: SecretStr) -> str:
    """Undo what people do to codes: lower case, separators, and look-alike characters."""
    code = re.sub(r"[\s-]", "", code.get_secret_value()).upper()
    return code.translate(str.maketrans("ILO", "110"))


async def _call(supabase: Supabase, user: User, function: str, arguments: dict | None = None):
    path = f"/rest/v1/rpc/{function}"
    try:
        response = await supabase.request("POST", path, user=user, json=arguments or {})
    except SupabaseUnavailable as error:
        LOG.error("%s: provider_unavailable (%s)", function, error)
        raise unavailable() from None
    if response.is_success:
        return response.json() if response.content else None
    if response.status_code == 401:
        raise HTTPException(401, "Sign in to continue.", headers={"WWW-Authenticate": "Bearer"})
    try:
        error = response.json()
        code, message = error["code"], error["message"]
    except (ValueError, LookupError, TypeError):
        code = message = None
    if code in ("PT403", "PT404", "PT409"):
        # Raised by our own functions, with a message meant for the user.
        raise HTTPException(int(code[2:]), message)
    if code == "42501":  # insufficient_privilege
        raise HTTPException(
            403, "This account cannot use the app. Confirm its email address first."
        )
    LOG.error("%s: provider_error status=%d", function, response.status_code)
    raise unavailable()
