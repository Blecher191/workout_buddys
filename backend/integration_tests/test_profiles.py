"""Private profiles through the real Data API."""

import pytest
from support import run_together


@pytest.fixture
def two_users(auth):
    owner, other = auth.verified_user("owner"), auth.verified_user("other")
    created = auth.rest("POST", "profiles", session=owner, body={"id": owner.user_id})
    assert created.status_code == 201
    return owner, other


def test_a_new_profile_has_defaults(auth, two_users):
    owner, _ = two_users
    [profile] = auth.rest("GET", "profiles", session=owner).json()
    assert profile["id"] == owner.user_id
    assert profile["display_name"] is None
    assert (profile["timezone"], profile["weight_unit"], profile["distance_unit"]) == (
        *("UTC", "kg", "km"),
    )


def test_another_user_cannot_read_change_create_or_delete_a_profile(auth, two_users, db):
    owner, other = two_users
    path = f"profiles?id=eq.{owner.user_id}"
    assert auth.rest("GET", path, session=other).json() == []
    assert auth.rest("PATCH", path, session=other, body={"display_name": "taken"}).json() == []
    assert auth.rest("DELETE", path, session=other).status_code == 403
    db.execute("delete from public.profiles where id = %s", (owner.user_id,))
    spoofed = auth.rest("POST", "profiles", session=other, body={"id": owner.user_id})
    assert spoofed.status_code == 403
    assert db.value("select count(*) from public.profiles") == 0


def test_signed_out_and_forged_requests_are_denied(auth, two_users):
    owner, _ = two_users
    assert auth.rest("GET", "profiles").status_code == 401
    head, payload, signature = owner.access_token.split(".")
    forged = f"{head}.{payload}.{signature[::-1]}"
    assert auth.rest("GET", "profiles", bearer=forged).status_code == 401


@pytest.mark.parametrize(
    "change",
    [
        "email_confirmed_at = null",
        "banned_until = now() + interval '1 hour'",
        "deleted_at = now()",
    ],
)
def test_the_data_api_checks_the_current_account_not_the_token(auth, two_users, db, change):
    """The token stays valid, so only the policies can deny these requests."""
    owner, other = two_users
    for user in two_users:
        db.execute(f"update auth.users set {change} where id = %s", (user.user_id,))
    assert auth.rest("GET", "profiles", session=owner).json() == []
    path = f"profiles?id=eq.{owner.user_id}"
    assert auth.rest("PATCH", path, session=owner, body={"weight_unit": "lb"}).json() == []
    created = auth.rest("POST", "profiles", session=other, body={"id": other.user_id})
    assert created.status_code == 403


def test_users_cannot_set_the_id_or_timestamps(auth, two_users):
    owner, other = two_users
    path = f"profiles?id=eq.{owner.user_id}"
    for body in ({"id": other.user_id}, {"created_at": "2000-01-01"}, {"updated_at": "2000-01-01"}):
        assert auth.rest("PATCH", path, session=owner, body=body).status_code == 403


@pytest.mark.parametrize(
    "body",
    [
        {"display_name": ""},
        {"display_name": " padded"},
        {"display_name": "two\nlines"},
        {"display_name": "x" * 51},
        {"timezone": "Mars/Olympus"},
        {"timezone": "posix/UTC"},
        {"weight_unit": "stone"},
        {"distance_unit": "furlong"},
    ],
)
def test_the_database_rejects_invalid_values(auth, two_users, body):
    owner, _ = two_users
    path = f"profiles?id=eq.{owner.user_id}"
    response = auth.rest("PATCH", path, session=owner, body=body)
    assert (response.status_code, response.json()["code"]) == (400, "23514")


def test_deleting_an_account_deletes_its_profile(two_users, db):
    owner, _ = two_users
    db.execute("delete from auth.users where id = %s", (owner.user_id,))
    assert db.value("select count(*) from public.profiles") == 0


def test_concurrent_first_inserts_leave_one_profile(auth, db):
    user = auth.verified_user()
    headers = {"Prefer": "resolution=ignore-duplicates"}
    path = "profiles?on_conflict=id"
    insert = lambda: auth.rest(  # noqa: E731
        "POST", path, session=user, body={"id": user.user_id}, headers=headers
    )
    assert all(response.is_success for response in run_together([insert] * 8))
    assert db.value("select count(*) from public.profiles") == 1


def test_updated_at_is_kept_by_the_database(db, two_users):
    db.execute("update public.profiles set updated_at = '2000-01-01'")
    assert db.value("select updated_at > now() - interval '1 minute' from public.profiles")
