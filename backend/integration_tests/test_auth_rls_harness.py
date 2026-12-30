"""Row-level security through real sign-ins and the real Data API, with no privileged shortcuts."""

import pytest


@pytest.fixture
def two_users(auth, notes):
    owner, other = auth.verified_user("owner"), auth.verified_user("other")
    created = auth.rest("POST", notes, session=owner, body={"body": "private"})
    assert created.status_code == 201
    return owner, other, created.json()[0]


def test_owner_can_read_and_change_their_own_row(auth, notes, two_users):
    owner, _, note = two_users
    assert note["owner_id"] == owner.user_id
    assert auth.rest("GET", notes, session=owner).json() == [note]
    changed = auth.rest("PATCH", f"{notes}?id=eq.{note['id']}", session=owner, body={"body": "new"})
    assert [row["body"] for row in changed.json()] == ["new"]


def test_another_user_cannot_read_change_or_delete_it(auth, notes, two_users, db):
    _, other, note = two_users
    path = f"{notes}?id=eq.{note['id']}"
    assert auth.rest("GET", path, session=other).json() == []
    assert auth.rest("PATCH", path, session=other, body={"body": "taken"}).json() == []
    assert auth.rest("DELETE", path, session=other).json() == []
    # The row is still there and unchanged, so the empty results above are denials.
    assert db.value("select body from public.harness_notes where id = %s", (note["id"],)) == (
        "private"
    )


def test_a_user_cannot_create_or_move_rows_to_another_owner(auth, notes, two_users):
    owner, other, note = two_users
    spoofed = auth.rest(
        "POST", notes, session=other, body={"body": "spoof", "owner_id": owner.user_id}
    )
    assert spoofed.status_code == 403
    moved = auth.rest(
        "PATCH", f"{notes}?id=eq.{note['id']}", session=owner, body={"owner_id": other.user_id}
    )
    assert moved.status_code == 403


def test_signed_out_and_forged_requests_are_denied(auth, notes, two_users):
    owner, _, _ = two_users
    assert auth.rest("GET", notes).status_code == 401
    head, payload, signature = owner.access_token.split(".")
    forged = f"{head}.{payload}.{signature[::-1]}"
    assert auth.rest("GET", notes, bearer=forged).status_code == 401


def test_an_unverified_account_cannot_sign_in(auth):
    response = auth.signup(email := "pending-user@example.test", password := "synthetic-pass-1")
    assert response.status_code == 200
    assert "access_token" not in response.json()
    assert auth.sign_in(email, password).status_code == 400
