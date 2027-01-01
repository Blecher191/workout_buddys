"""A signed-in user's own profile.

Row-level security decides access. Requests carry the user's token, so a mistake here cannot reach
another person's profile.
"""

import logging
import re
from datetime import datetime
from typing import Annotated, Literal

import httpx2
from fastapi import APIRouter, HTTPException
from pydantic import AfterValidator, BaseModel, ConfigDict, Field, model_validator

from app.auth import AccountsDep, CurrentUser, unavailable
from app.supabase import Supabase, SupabaseUnavailable, User

LOG = logging.getLogger("app.profiles")

router = APIRouter(tags=["profile"])

_PATH = "/rest/v1/profiles"


def clean_name(value: str, limit: int) -> str:
    value = value.strip()
    if not 1 <= len(value) <= limit or re.search(r"[\x00-\x1f\x7f-\x9f]", value):
        raise ValueError(f"use 1 to {limit} characters, without control characters")
    return value


def _display_name(value: str) -> str:
    return clean_name(value, 50)


class Profile(BaseModel):
    id: str
    display_name: str | None
    timezone: str
    weight_unit: Literal["kg", "lb"]
    distance_unit: Literal["km", "mi"]
    created_at: datetime
    updated_at: datetime


class ProfileUpdate(BaseModel):
    """Fields to change. Anything left out stays as it is."""

    model_config = ConfigDict(extra="forbid")

    display_name: Annotated[str, AfterValidator(_display_name)] = ""
    # The database checks that the zone exists.
    timezone: Annotated[str, Field(pattern=r"^[A-Za-z0-9_+/-]{1,64}$")] = ""
    weight_unit: Literal["kg", "lb"] = "kg"
    distance_unit: Literal["km", "mi"] = "km"

    @model_validator(mode="after")
    def _not_empty(self) -> "ProfileUpdate":
        if not self.model_fields_set:
            raise ValueError("include at least one field to change")
        return self


@router.get("/profile")
async def read_profile(user: CurrentUser, accounts: AccountsDep) -> Profile:
    """Your profile. The first request after confirming your email creates it."""
    return await _get_or_create(accounts.supabase, user)


@router.patch("/profile")
async def update_profile(body: ProfileUpdate, user: CurrentUser, accounts: AccountsDep) -> Profile:
    await _get_or_create(accounts.supabase, user)
    response = await _call(
        accounts.supabase,
        user,
        "PATCH",
        params={"id": f"eq.{user.id}"},
        json=body.model_dump(exclude_unset=True),
        prefer="return=representation",
    )
    return _only(response)


async def _get_or_create(supabase: Supabase, user: User) -> Profile:
    mine = {"id": f"eq.{user.id}"}
    response = await _call(supabase, user, "GET", params=mine)
    if not response.json():
        # Safe to repeat: simultaneous first requests still leave one profile.
        await _call(
            supabase,
            user,
            "POST",
            params={"on_conflict": "id"},
            json={"id": user.id},
            prefer="resolution=ignore-duplicates,return=minimal",
        )
        response = await _call(supabase, user, "GET", params=mine)
    return _only(response)


def _only(response: httpx2.Response) -> Profile:
    rows = response.json()
    if len(rows) != 1:
        raise _denied()
    return Profile(**rows[0])


def _denied() -> HTTPException:
    return HTTPException(403, "This account cannot use the app. Confirm its email address first.")


async def _call(supabase: Supabase, user: User, method: str, **kwargs) -> httpx2.Response:
    try:
        response = await supabase.request(method, _PATH, user=user, **kwargs)
    except SupabaseUnavailable as error:
        LOG.error("profile: provider_unavailable (%s)", error)
        raise unavailable() from None
    if response.is_success:
        return response
    if response.status_code == 401:
        raise HTTPException(401, "Sign in to continue.", headers={"WWW-Authenticate": "Bearer"})
    try:
        code = response.json().get("code")
    except ValueError:
        code = None
    if code == "42501":  # insufficient_privilege, which includes row-level security
        raise _denied()
    if code == "23503":  # foreign_key_violation: the account was deleted
        raise _denied()
    if code == "23514":  # check_violation
        raise HTTPException(422, "One of the values is not allowed. Check the time zone.")
    LOG.error("profile: provider_error status=%d", response.status_code)
    raise unavailable()
