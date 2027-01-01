"""Groups, members and invitations, used by independent signed-in people.

Most requests go through FastAPI. Tests that say "direct" call the Data API without it, as anyone
with a token could. `db` is privileged: it prepares data and checks results only.
"""

import hashlib
import json
import logging
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from functools import partial

import leak_scan
import psycopg
import pytest
from support import run_together

FUNCTIONS = {
    "create_group": {"p_name": "Group"},
    "list_groups": {},
    "list_group_members": {"p_group_id": None},
    "delete_group": {"p_group_id": None},
    "leave_group": {"p_group_id": None},
    "remove_group_member": {"p_group_id": None, "p_membership_id": None},
    "transfer_group": {"p_group_id": None, "p_membership_id": None},
    "create_group_invitation": {"p_group_id": None},
    "list_group_invitations": {"p_group_id": None},
    "revoke_group_invitation": {"p_group_id": None, "p_invitation_id": None},
    "join_group": {"p_secret_digest": "0" * 64},
    "join_group_result": {"p_secret_digest": "0" * 64},
}


def digest(secret):
    return hashlib.sha256(secret.encode()).hexdigest()


class Person:
    """One signed-in user of the backend."""

    def __init__(self, backend, auth, label):
        self._client = backend.client
        self._auth = auth
        self.session = auth.verified_user(label)
        self.id = self.session.user_id

    def request(self, method, path, body=None):
        headers = {"Authorization": f"Bearer {self.session.access_token}"}
        return self._client.request(method, f"/groups{path}", headers=headers, json=body)

    def ok(self, method, path, body=None):
        response = self.request(method, path, body)
        assert response.is_success, (response.status_code, response.text)
        return response.json() if response.content else None

    def direct(self, function, **arguments):
        return self._auth.rest("POST", f"rpc/{function}", session=self.session, body=arguments)

    def create(self, name="Lifters", **extra):
        return self.ok("POST", "", {"name": name, **extra})["id"]

    def groups(self):
        return {group["id"]: group["is_owner"] for group in self.ok("GET", "")}

    def members(self, group):
        return self.ok("GET", f"/{group}/members")

    def membership(self, group):
        [mine] = [member for member in self.members(group) if member["is_me"]]
        return mine["membership_id"]

    def invite(self, group, **options):
        return self.ok("POST", f"/{group}/invitations", options)

    def uses(self, group, invitation):
        rows = self.ok("GET", f"/{group}/invitations")
        [row] = [row for row in rows if row["id"] == invitation["id"]]
        return row["use_count"]

    def join(self, invitation, by="code"):
        return self.request("POST", "/join", {by: invitation[by]}).status_code

    def leave(self, group):
        return self.request("DELETE", f"/{group}/members/me").status_code

    def remove(self, group, membership):
        return self.request("DELETE", f"/{group}/members/{membership}").status_code

    def transfer(self, group, membership):
        path = f"/{group}/transfer"
        return self.request("POST", path, {"membership_id": membership}).status_code

    def revoke(self, group, invitation):
        return self.request("DELETE", f"/{group}/invitations/{invitation['id']}").status_code

    def delete(self, group):
        return self.request("DELETE", f"/{group}").status_code


@pytest.fixture
def person(backend, auth):
    return lambda label: Person(backend, auth, label)


@pytest.fixture
def owner(person):
    return person("owner")


@pytest.fixture
def friend(person):
    return person("friend")


BOTH = pytest.mark.parametrize("by", ["code", "link_secret"])
# Auth can delete an account, or mark it as deleted and keep its row.
DELETIONS = pytest.mark.parametrize("soft", [False, True], ids=["hard", "soft"])


def expire(db, invitation):
    db.execute(
        "update private.group_invitations set expires_at = clock_timestamp() where id = %s",
        (invitation["id"],),
    )


# Groups


def test_the_creator_is_owner_and_member_at_once(owner, friend):
    group = owner.create()
    assert owner.groups() == {group: True}
    [member] = owner.members(group)
    assert member["is_owner"] and member["is_me"]
    assert friend.groups() == {}


def test_a_failed_creation_leaves_nothing_behind(owner, db):
    db.execute(
        "create function public.forced_failure() returns trigger language plpgsql as"
        " $$ begin raise exception 'forced test failure'; end; $$;"
        "create trigger zz_fail after insert on public.group_memberships"
        " for each row execute function public.forced_failure();"
    )
    try:
        assert owner.request("POST", "", {"name": "Lifters"}).status_code == 503
    finally:
        db.execute("drop function public.forced_failure() cascade")
    assert db.value("select count(*) from public.groups") == 0


def test_repeating_a_creation_with_the_same_id_makes_one_group(owner, friend):
    chosen = str(uuid.uuid4())
    create = lambda: owner.create(id=chosen)  # noqa: E731
    assert set(run_together([create] * 6)) == {chosen}
    assert owner.groups() == {chosen: True}
    assert len(owner.members(chosen)) == 1
    taken = friend.request("POST", "", {"name": "Mine", "id": chosen})
    assert taken.status_code == 409
    assert friend.groups() == {}


def test_people_can_be_in_several_groups_and_see_only_their_own(owner, friend, person):
    first, second = owner.create("First"), friend.create("Second")
    assert friend.join(owner.invite(first)) == 200
    assert friend.groups() == {first: False, second: True}
    assert owner.groups() == {first: True}
    # A group you are not in looks like one that does not exist.
    for group in (second, str(uuid.uuid4())):
        for method, path, body in (
            ("GET", "/members", None),
            ("DELETE", "", None),
            ("GET", "/invitations", None),
            ("POST", "/invitations", {}),
            ("DELETE", f"/invitations/{uuid.uuid4()}", None),
            ("DELETE", f"/members/{uuid.uuid4()}", None),
            ("POST", "/transfer", {"membership_id": str(uuid.uuid4())}),
        ):
            response = owner.request(method, f"/{group}{path}", body)
            answer = (response.status_code, response.json()["detail"])
            assert answer == (404, "No such group."), (method, path)
        assert owner.leave(group) == 204
    assert len(friend.members(second)) == 1


def test_members_see_display_names_and_nothing_else(owner, friend, auth):
    for person_, name in ((owner, "Ada"), (friend, "Bob")):
        path = f"profiles?id=eq.{person_.id}"
        auth.rest("POST", "profiles", session=person_.session, body={"id": person_.id})
        auth.rest("PATCH", path, session=person_.session, body={"display_name": name})
    group = owner.create()
    friend.join(owner.invite(group))
    answer = friend.request("GET", f"/{group}/members")
    assert [(m["display_name"], m["is_owner"], m["is_me"]) for m in answer.json()] == [
        ("Ada", True, False),
        ("Bob", False, True),
    ]
    raw = friend.direct("list_group_members", p_group_id=group)
    for text in (answer.text, raw.text):
        assert owner.id not in text and owner.session.email not in text
    assert set(raw.json()[0]) == {
        *("membership_id", "display_name", "is_owner", "is_me", "joined_at"),
    }
    rows = auth.rest("GET", f"profiles?id=eq.{owner.id}", session=friend.session)
    assert rows.json() == []


# Joining


@BOTH
def test_joining_by_code_or_link_uses_one_place(owner, friend, by):
    group = owner.create()
    invitation = owner.invite(group)
    assert invitation["max_uses"] == 10
    assert len(invitation["code"].replace("-", "")) == 12
    assert len(invitation["link_secret"]) >= 43
    assert friend.join(invitation, by) == 200
    membership = friend.membership(group)
    # Repeating it, in either format, changes nothing.
    assert friend.join(invitation, "code") == friend.join(invitation, "link_secret") == 200
    assert friend.membership(group) == membership
    assert owner.uses(group, invitation) == 1
    # So does an owner using their own invitation, or a member using another one.
    another = owner.invite(group)
    assert owner.join(another, by) == friend.join(another, by) == 200
    assert owner.uses(group, another) == 0
    assert len(owner.members(group)) == 2


@BOTH
def test_expired_revoked_and_made_up_secrets_fail_alike(owner, friend, db, by):
    group = owner.create()
    revoked, expired = owner.invite(group), owner.invite(group)
    assert owner.revoke(group, revoked) == owner.revoke(group, revoked) == 204
    expire(db, expired)
    made_up = {"code": "0000-0000-0000", "link_secret": "x" * 43}
    answers = {
        friend.request("POST", "/join", {by: invitation[by]}).text
        for invitation in (revoked, expired, made_up)
    }
    assert len(answers) == 1
    assert friend.groups() == {}
    assert owner.uses(group, revoked) == owner.uses(group, expired) == 0


def test_invitations_last_seven_days(owner, db):
    owner.invite(owner.create())
    assert db.value(
        "select expires_at - created_at = interval '7 days' from private.group_invitations"
    )


def test_revoking_an_invitation_keeps_people_who_joined(owner, friend, person):
    group = owner.create()
    invitation = owner.invite(group)
    friend.join(invitation)
    owner.revoke(group, invitation)
    assert friend.groups() == {group: False}
    assert person("late").join(invitation, "link_secret") == 404


@pytest.mark.parametrize("places", [1, 2])
def test_simultaneous_claims_on_the_last_places_respect_the_limit(owner, person, places):
    group = owner.create()
    invitation = owner.invite(group, max_uses=places)
    people = [person(f"racer{n}") for n in range(6)]
    formats = ["code", "link_secret"] * 3
    results = run_together(
        [lambda p=p, by=by: p.join(invitation, by) for p, by in zip(people, formats, strict=True)]
    )
    assert sorted(results) == [200] * places + [404] * (6 - places)
    assert len(owner.members(group)) == 1 + places
    assert owner.uses(group, invitation) == places


def test_simultaneous_retries_by_one_person_use_one_place(owner, friend):
    group = owner.create()
    invitation = owner.invite(group)
    assert set(run_together([lambda: friend.join(invitation)] * 6)) == {200}
    assert len(owner.members(group)) == 2
    assert owner.uses(group, invitation) == 1


@pytest.mark.parametrize("max_uses", [0, 101])
def test_the_number_of_uses_is_bounded(owner, max_uses):
    group = owner.create()
    path = f"/{group}/invitations"
    assert owner.request("POST", path, {"max_uses": max_uses}).status_code == 422
    direct = owner.direct("create_group_invitation", p_group_id=group, p_max_uses=max_uses)
    assert (direct.status_code, direct.json()["code"]) == (400, "23514")


# Leaving, removal and ownership


@BOTH
def test_someone_who_left_can_return_with_the_same_invitation(owner, friend, person, db, by):
    group = owner.create()
    invitation = owner.invite(group, max_uses=1)
    friend.join(invitation)
    before = friend.membership(group)
    assert friend.leave(group) == friend.leave(group) == 204
    assert friend.groups() == {}
    assert friend.request("GET", f"/{group}/members").status_code == 404
    # Their use stays spent, so nobody else can take it, and returning costs no other.
    assert person("other").join(invitation, by) == 404
    assert friend.join(invitation, by) == 200
    assert friend.membership(group) != before
    assert owner.uses(group, invitation) == 1
    # But not once the invitation has been revoked or has expired.
    friend.leave(group)
    owner.revoke(group, invitation)
    assert friend.join(invitation, by) == 404
    another = owner.invite(group)
    friend.join(another)
    friend.leave(group)
    expire(db, another)
    assert friend.join(another, by) == 404
    assert friend.groups() == {}


def test_removing_a_membership_that_already_ended_does_nothing(owner, friend, db):
    group = owner.create()
    invitation = owner.invite(group)
    friend.join(invitation)
    old = friend.membership(group)
    friend.leave(group)
    # Also when the person returns at that moment: the owner acted on the earlier membership.
    join = ("join_group", (digest(invitation["link_secret"]),))
    assert finish_while_waiting(db, friend, *join, lambda: owner.remove(group, old)) == 204
    current = friend.membership(group)
    assert current != old
    assert owner.remove(group, current) == 204
    assert friend.join(invitation) == 404


@BOTH
def test_a_removed_member_needs_an_invitation_issued_later(owner, friend, person, by):
    group = owner.create()
    used, unused = owner.invite(group), owner.invite(group)
    friend.join(used)
    membership = friend.membership(group)
    assert owner.remove(group, membership) == 204
    assert friend.groups() == {}
    assert friend.join(used, by) == friend.join(unused, by) == 404
    assert (owner.uses(group, used), owner.uses(group, unused)) == (1, 0)
    # Other people, and the same person's other groups, are not affected.
    assert person("other").join(unused, by) == 200
    elsewhere = friend.create("Elsewhere")
    assert friend.groups() == {elsewhere: True}

    later = owner.invite(group)
    # Repeating the removal must not cancel the new invitation.
    assert owner.remove(group, membership) == 204
    assert friend.join(later, by) == 200
    assert friend.membership(group) != membership
    # The old ones stay refused even after leaving voluntarily.
    friend.leave(group)
    assert friend.join(used, by) == friend.join(unused, by) == 404
    assert friend.join(later, by) == 200


def test_removal_counts_only_in_that_group(owner, friend):
    first, second = owner.create("First"), owner.create("Second")
    invitation = owner.invite(second)
    friend.join(owner.invite(first))
    owner.remove(first, friend.membership(first))
    assert friend.join(invitation) == 200


def test_only_the_owner_manages_the_group(owner, friend, person):
    group = owner.create()
    invitation = owner.invite(group)
    third = person("third")
    friend.join(invitation)
    third.join(invitation)
    for method, path, body in (
        ("DELETE", "", None),
        ("GET", "/invitations", None),
        ("POST", "/invitations", {}),
        ("DELETE", f"/invitations/{invitation['id']}", None),
        ("DELETE", f"/members/{third.membership(group)}", None),
        ("DELETE", f"/members/{owner.membership(group)}", None),
        ("POST", "/transfer", {"membership_id": friend.membership(group)}),
    ):
        assert friend.request(method, f"/{group}{path}", body).status_code == 403, (method, path)
    assert len(owner.members(group)) == 3
    assert third.join(invitation) == 200


def test_the_owner_must_transfer_or_delete_before_leaving(owner, friend):
    group = owner.create()
    friend.join(owner.invite(group))
    old, new = owner.membership(group), friend.membership(group)
    assert owner.leave(group) == owner.remove(group, old) == 409
    assert owner.transfer(group, str(uuid.uuid4())) == 404
    # Repeating a transfer succeeds, although the caller no longer owns the group.
    assert owner.transfer(group, new) == owner.transfer(group, new) == 204
    assert (owner.groups(), friend.groups()) == ({group: False}, {group: True})
    assert owner.transfer(group, old) == 403
    assert owner.request("POST", f"/{group}/invitations", {}).status_code == 403
    assert friend.remove(group, old) == 204
    assert owner.groups() == {}


def test_ownership_cannot_go_to_a_member_of_another_group(owner, friend):
    group, other = owner.create(), friend.create()
    outsider = friend.membership(other)
    assert owner.transfer(group, outsider) == 404
    assert owner.remove(group, outsider) == 204
    assert friend.groups() == {other: True}
    invitation = friend.invite(other)
    assert owner.revoke(group, invitation) == 404
    assert owner.join(invitation) == 200


def test_deleting_a_group_keeps_workouts(owner, friend, auth, db):
    group = owner.create()
    invitation = owner.invite(group)
    friend.join(invitation)
    workout = auth.rest(
        *("POST", "workout_sessions"),
        session=friend.session,
        body={"occurred_on": "2026-12-31", "notes": "mine"},
    )
    assert workout.status_code == 201
    assert owner.delete(group) == 204
    assert owner.delete(group) == 404
    assert owner.groups() == friend.groups() == {}
    assert friend.join(invitation) == 404
    kept = auth.rest("GET", "workout_sessions", session=friend.session)
    assert kept.json() == workout.json()
    for table in ("public.group_memberships", "private.group_invitations"):
        assert db.value(f"select count(*) from {table}") == 0, table


# Deleting accounts


def add_records(auth, person_):
    """A profile and a workout."""
    auth.rest("POST", "profiles", session=person_.session, body={"id": person_.id})
    workout = {"occurred_on": "2026-12-31", "notes": "mine"}
    created = auth.rest("POST", "workout_sessions", session=person_.session, body=workout)
    assert created.status_code == 201


def records(db):
    """Everything that deleting an account could change."""
    tables = [
        *("auth.users", "auth.identities", "auth.sessions", "auth.refresh_tokens"),
        *("public.profiles", "public.workout_sessions", "public.groups"),
        *("public.group_memberships", "private.app_invitations", "private.group_invitations"),
        *("private.group_invitation_redemptions", "private.group_removals"),
        *("private.group_join_attempts",),
    ]
    return {t: sorted(map(repr, db.execute(f"select * from {t}").fetchall())) for t in tables}


@DELETIONS
@pytest.mark.parametrize("alone", [True, False])
def test_an_account_that_owns_a_group_cannot_be_deleted(owner, friend, auth, db, alone, soft):
    group, joined = owner.create(), friend.create()
    owner.join(friend.invite(joined))
    invitation = owner.invite(group)
    if not alone:
        friend.join(invitation)
    add_records(auth, owner)
    before = records(db)
    for _ in range(2):
        assert auth.admin_delete(owner.id, soft).status_code == 500
        assert records(db) == before
    assert owner.groups() == {group: True, joined: False}


def test_privileged_sql_cannot_delete_an_owner_either(owner, db):
    group = owner.create()
    before = records(db)
    for statement in (
        "delete from auth.users where id = %s",
        "update auth.users set deleted_at = now() where id = %s",
        # The owner's membership cannot disappear from under the group.
        "delete from public.group_memberships where user_id = %s",
    ):
        with pytest.raises((psycopg.errors.RestrictViolation, psycopg.errors.ForeignKeyViolation)):
            db.execute(statement, (owner.id,))
        assert records(db) == before
    assert owner.groups() == {group: True}


@DELETIONS
def test_an_account_can_be_deleted_once_every_group_is_resolved(owner, friend, auth, db, soft):
    kept, unwanted, solo = (owner.create(name) for name in ("Kept", "Unwanted", "Solo"))
    invitation = owner.invite(kept, max_uses=1)
    friend.join(invitation)
    friend.join(owner.invite(unwanted))
    add_records(auth, owner)
    add_records(auth, friend)
    places = "select count(*) from auth.users where deleted_at is null"
    accounts = db.value(places)

    # Each group needs its own decision.
    assert owner.transfer(kept, friend.membership(kept)) == 204
    assert auth.admin_delete(owner.id, soft).status_code == 500
    assert owner.delete(unwanted) == 204
    assert auth.admin_delete(owner.id, soft).status_code == 500
    assert owner.delete(solo) == 204
    assert auth.admin_delete(owner.id, soft).status_code == 200

    assert owner.request("GET", "").status_code == 403
    assert friend.groups() == {kept: True}
    assert friend.uses(kept, invitation) == 1
    assert len(auth.rest("GET", "workout_sessions", session=friend.session).json()) == 1
    # The account's place is free again, and its app invitation stays used.
    assert db.value(places) == accounts - 1
    email = (owner.session.email,)
    assert db.value(
        "select redeemed_at is not null from private.app_invitations where email = %s", email
    )
    assert [member["is_me"] for member in friend.members(kept)] == [True]
    if not soft:
        for table, column in (("profiles", "id"), ("workout_sessions", "user_id")):
            count = f"select count(*) from public.{table} where {column} = %s"
            assert db.value(count, (owner.id,)) == 0, table


@DELETIONS
def test_deleting_a_members_account_ends_only_their_membership(owner, friend, auth, soft):
    group = owner.create()
    invitation = owner.invite(group, max_uses=1)
    friend.join(invitation)
    assert auth.admin_delete(friend.id, soft).status_code == 200
    assert owner.groups() == {group: True}
    assert len(owner.members(group)) == 1
    # A deleted account does not give its use back.
    assert owner.uses(group, invitation) == 1


def test_an_account_marked_as_deleted_disappears_from_its_groups(owner, friend, auth, db):
    """Their token is still valid, and Auth keeps their row and our records of them."""
    for person_, name in ((owner, "Ada"), (friend, "Bob")):
        add_records(auth, person_)
        path = f"profiles?id=eq.{person_.id}"
        auth.rest("PATCH", path, session=person_.session, body={"display_name": name})
    group, unused = owner.create(), friend.create("Theirs")
    invitation = owner.invite(group)
    friend.join(invitation)
    later = friend.invite(unused)
    old = {person_.id: person_.membership(group) for person_ in (owner, friend)}
    assert owner.transfer(group, old[friend.id]) == 204
    assert auth.admin_delete(owner.id, soft=True).status_code == 200

    for answer in (
        friend.request("GET", f"/{group}/members"),
        friend.direct("list_group_members", p_group_id=group),
    ):
        assert [member["display_name"] for member in answer.json()] == ["Bob"]
        assert "Ada" not in answer.text and old[owner.id] not in answer.text
    assert friend.transfer(group, old[owner.id]) == 404
    assert friend.remove(group, old[owner.id]) == 204

    before = records(db)
    arguments = {
        "p_group_id": group,
        "p_membership_id": old[friend.id],
        "p_invitation_id": invitation["id"],
    }
    for function, defaults in FUNCTIONS.items():
        body = {name: arguments.get(name, value) for name, value in defaults.items()}
        refused = owner.direct(function, **body)
        assert (refused.status_code, refused.json()["code"]) == (403, "42501"), function
    for by in ("code", "link_secret"):
        assert owner.join(invitation, by) == owner.join(later, by) == 403
    assert owner.request("GET", "").status_code == 403
    assert records(db) == before
    # Only the membership ended. The private records stay, and nobody can read them.
    for table, column in (("profiles", "id"), ("workout_sessions", "user_id")):
        count = f"select count(*) from public.{table} where {column} = %s"
        assert db.value(count, (owner.id,)) == 1, table
        assert auth.rest("GET", table, session=owner.session).json() == []


def test_a_group_goes_only_to_a_current_member(owner, friend, person, auth):
    group = owner.create()
    invitation = owner.invite(group)
    friend.join(invitation)
    stale = friend.membership(group)
    friend.leave(group)
    friend.join(invitation)
    deleted, marked = person("deleted"), person("marked")
    gone = []
    for member, soft in ((deleted, False), (marked, True)):
        member.join(invitation)
        gone.append(member.membership(group))
        assert auth.admin_delete(member.id, soft).status_code == 200
    for membership in (stale, *gone):
        assert owner.transfer(group, membership) == 404
    # Members and outsiders cannot resolve someone else's group.
    assert friend.transfer(group, friend.membership(group)) == friend.delete(group) == 403
    outsider = person("outsider")
    assert outsider.transfer(group, stale) == outsider.delete(group) == 404
    assert owner.groups() == {group: True}
    assert auth.admin_delete(owner.id).status_code == 500


@DELETIONS
def test_a_resolution_or_deletion_that_fails_can_be_repeated(owner, friend, auth, db, soft):
    first, second = owner.create("First"), owner.create("Second")
    friend.join(owner.invite(first))
    membership = friend.membership(first)
    before = records(db)
    for function, arguments in (
        ("transfer_group", (first, membership)),
        ("delete_group", (second,)),
    ):
        with open_transaction(db, owner, function, *arguments) as connection:
            connection.rollback()
        assert records(db) == before
        assert auth.admin_delete(owner.id, soft).status_code == 500
    assert owner.transfer(first, membership) == owner.transfer(first, membership) == 204
    assert owner.delete(second) == 204

    # Fails at the very end, after the account's other records have been deleted.
    before = records(db)
    db.execute(
        "create function public.forced_failure() returns trigger language plpgsql as"
        " $$ begin raise exception 'forced test failure'; end; $$;"
        "create constraint trigger zz_fail after update or delete on auth.users"
        " deferrable initially deferred"
        " for each row execute function public.forced_failure();"
    )
    try:
        assert auth.admin_delete(owner.id, soft).status_code == 500
    finally:
        db.execute("drop function public.forced_failure() cascade")
    assert records(db) == before
    assert auth.admin_delete(owner.id, soft).status_code == 200
    assert friend.groups() == {first: True}


# Races, with the order controlled


@contextmanager
def open_transaction(db, person_, function, *arguments):
    """Run a function as this person and keep its transaction open until the block ends."""
    with db.new_connection() as connection:
        connection.execute("select set_config('request.jwt.claim.sub', %s, true)", (person_.id,))
        connection.execute("set local role authenticated")
        marks = ", ".join(["%s"] * len(arguments))
        connection.execute(f"select public.{function}({marks})", arguments)
        yield connection
        connection.commit()


@contextmanager
def open_deletion(db, person_, soft):
    """Delete this person's account and keep the transaction open until the block ends."""
    with db.new_connection() as connection:
        statement = "update auth.users set deleted_at = now()" if soft else "delete from auth.users"
        connection.execute(f"{statement} where id = %s", (person_.id,))
        yield connection
        connection.commit()


def finish_behind(db, transaction, request):
    """Start the request while the transaction is open, and commit once the request waits."""
    waiting = "select count(*) from pg_locks where not granted"
    with ThreadPoolExecutor(max_workers=1) as pool:
        with transaction:
            pending = pool.submit(request)
            deadline = time.monotonic() + 5
            while not db.value(waiting):
                assert not pending.done(), "the request did not wait"
                assert time.monotonic() < deadline
                time.sleep(0.01)
        return pending.result(timeout=10)


def finish_while_waiting(db, person_, function, arguments, request):
    return finish_behind(db, open_transaction(db, person_, function, *arguments), request)


def test_a_join_that_overlaps_a_removal_revocation_or_deletion_fails(owner, friend, person, db):
    group = owner.create()
    invitation = owner.invite(group)
    friend.join(invitation)
    removal = ("remove_group_member", (group, friend.membership(group)))
    assert finish_while_waiting(db, owner, *removal, lambda: friend.join(invitation)) == 404
    assert friend.groups() == {}

    late = person("late")
    revocation = ("revoke_group_invitation", (group, invitation["id"]))
    assert finish_while_waiting(db, owner, *revocation, lambda: late.join(invitation)) == 404
    invitation = owner.invite(group)
    deletion = ("delete_group", (group,))
    assert finish_while_waiting(db, owner, *deletion, lambda: late.join(invitation)) == 404
    assert late.groups() == {}


def test_a_removal_that_overlaps_a_return_still_removes(owner, friend, db):
    group = owner.create()
    invitation = owner.invite(group)
    friend.join(invitation)
    membership = friend.membership(group)
    for by in ("code", "link_secret"):
        secret = invitation[by].replace("-", "") if by == "code" else invitation[by]
        call = ("join_group", (digest(secret),))
        remove = partial(owner.remove, group, membership)
        assert finish_while_waiting(db, friend, *call, remove) == 204
        assert friend.groups() == {}
        assert friend.join(invitation, by) == 404
        invitation = owner.invite(group)
        friend.join(invitation)
        membership = friend.membership(group)


def test_removals_and_returns_at_the_same_moment_never_restore_access(owner, friend, db):
    group = owner.create()
    for _ in range(5):
        db.execute("delete from private.group_join_attempts")
        invitation = owner.invite(group)
        assert friend.join(invitation) == 200
        membership = friend.membership(group)
        run_together(
            [
                lambda m=membership: owner.remove(group, m),
                lambda i=invitation: friend.join(i, "code"),
                lambda i=invitation: friend.join(i, "link_secret"),
            ]
        )
        assert friend.groups() == {}


def test_a_transfer_that_overlaps_a_departure_keeps_one_owner(owner, friend, db):
    group = owner.create()
    friend.join(owner.invite(group))
    transfer = ("transfer_group", (group, friend.membership(group)))
    assert finish_while_waiting(db, owner, *transfer, lambda: friend.leave(group)) == 409
    assert friend.groups() == {group: True}
    mine = owner.membership(group)
    leave = ("leave_group", (group,))
    assert finish_while_waiting(db, owner, *leave, lambda: friend.transfer(group, mine)) == 404
    assert friend.groups() == {group: True}


@DELETIONS
def test_a_deletion_waits_for_the_person_to_become_an_owner(owner, friend, auth, db, soft):
    group = owner.create()
    friend.join(owner.invite(group))
    delete = lambda person_: auth.admin_delete(person_.id, soft).status_code  # noqa: E731
    transfer = ("transfer_group", (group, friend.membership(group)))
    assert finish_while_waiting(db, owner, *transfer, lambda: delete(friend)) == 500
    assert friend.groups() == {group: True}
    creation = ("create_group", ("New",))
    assert finish_while_waiting(db, owner, *creation, lambda: delete(owner)) == 500
    assert sorted(owner.groups().values()) == [False, True]


@DELETIONS
def test_nobody_becomes_an_owner_while_their_account_is_deleted(owner, friend, db, soft):
    group = owner.create()
    friend.join(owner.invite(group))
    transfer = partial(owner.transfer, group, friend.membership(group))
    assert finish_behind(db, open_deletion(db, friend, soft), transfer) == 404
    assert owner.groups() == {group: True}
    owner.delete(group)
    create = partial(owner.direct, "create_group", p_name="Late")
    refused = finish_behind(db, open_deletion(db, owner, soft), create)
    assert (refused.status_code, refused.json()["code"]) == (403, "42501")
    assert db.value("select count(*) from public.groups") == 0


@DELETIONS
def test_joining_cannot_overlap_the_deletion_of_the_account(owner, friend, person, auth, db, soft):
    group = owner.create()
    invitation = owner.invite(group)
    join = ("join_group", (digest(invitation["link_secret"]),))
    delete = lambda: auth.admin_delete(friend.id, soft).status_code  # noqa: E731
    assert finish_while_waiting(db, friend, *join, delete) == 200
    assert len(owner.members(group)) == 1
    late = person("late")
    request = partial(late.join, invitation)
    assert finish_behind(db, open_deletion(db, late, soft), request) == 403
    assert len(owner.members(group)) == 1


STRICTER = pytest.mark.parametrize("level", ["REPEATABLE_READ", "SERIALIZABLE"])


@STRICTER
@DELETIONS
@pytest.mark.parametrize("change", ["transfer", "create", "join"])
def test_a_deletion_with_an_old_snapshot_is_refused(owner, friend, auth, db, change, soft, level):
    """The deleting transaction starts first, so it cannot see the change that commits next."""
    group = owner.create()
    invitation = owner.invite(group)
    if change == "transfer":
        friend.join(invitation)
    with db.new_connection() as connection:
        connection.isolation_level = psycopg.IsolationLevel[level]
        seen = connection.execute("select count(*) from public.group_memberships").fetchone()
        if change == "transfer":
            assert owner.transfer(group, friend.membership(group)) == 204
        elif change == "create":
            friend.create("New")
        else:
            assert friend.join(invitation) == 200
        before = records(db)
        again = connection.execute("select count(*) from public.group_memberships").fetchone()
        assert again == seen, "the snapshot is not old"
        statement = "update auth.users set deleted_at = now()" if soft else "delete from auth.users"
        with pytest.raises(psycopg.Error) as error:
            connection.execute(f"{statement} where id = %s", (friend.id,))
        connection.rollback()
    if soft:
        assert error.value.sqlstate == "WB003"
    assert records(db) == before
    # Auth itself uses the default level, and applies the usual rule.
    expected = 200 if change == "join" else 500
    assert auth.admin_delete(friend.id, soft).status_code == expected


@STRICTER
def test_group_functions_refuse_isolation_levels_with_old_snapshots(owner, db, level):
    with db.new_connection() as connection:
        connection.isolation_level = psycopg.IsolationLevel[level]
        connection.execute("select set_config('request.jwt.claim.sub', %s, true)", (owner.id,))
        connection.execute("set local role authenticated")
        with pytest.raises(psycopg.Error) as error:
            connection.execute("select public.create_group('Late')")
        connection.rollback()
    assert error.value.sqlstate == "WB003"
    assert owner.groups() == {}


def test_an_owners_deletion_waits_for_a_group_to_be_resolved(owner, friend, auth, db):
    group = owner.create()
    friend.join(owner.invite(group))
    transfer = ("transfer_group", (group, friend.membership(group)))
    delete = lambda person_: auth.admin_delete(person_.id).status_code  # noqa: E731
    assert finish_while_waiting(db, owner, *transfer, lambda: delete(owner)) == 200
    assert friend.groups() == {group: True}
    deletion = ("delete_group", (group,))
    assert finish_while_waiting(db, friend, *deletion, lambda: delete(friend)) == 200
    assert db.value("select count(*) from public.groups") == 0


def test_removing_a_member_whose_account_is_being_deleted(owner, friend, person, auth, db):
    group = owner.create()
    invitation = owner.invite(group)
    friend.join(invitation)
    remove = partial(owner.remove, group, friend.membership(group))
    assert finish_behind(db, open_deletion(db, friend, False), remove) == 204
    other = person("other")
    other.join(invitation)
    removal = ("remove_group_member", (group, other.membership(group)))
    delete = lambda: auth.admin_delete(other.id).status_code  # noqa: E731
    assert finish_while_waiting(db, owner, *removal, delete) == 200
    assert len(owner.members(group)) == 1


@DELETIONS
def test_transfers_and_deletions_at_the_same_moment_never_lose_a_group(
    owner, person, auth, db, soft
):
    group = owner.create()
    invitation = owner.invite(group)
    for n in range(4):
        member = person(f"member{n}")
        member.join(invitation)
        membership = member.membership(group)
        run_together(
            [
                partial(owner.transfer, group, membership),
                partial(auth.admin_delete, member.id, soft),
                partial(auth.admin_delete, owner.id, soft),
            ]
        )
        [(owner_id, gone)] = db.execute(
            "select u.id::text, u.deleted_at is not null from public.groups g"
            " join auth.users u on u.id = g.owner_id where g.id = %s",
            (group,),
        ).fetchall()
        assert not gone
        if owner_id != owner.id:
            assert owner_id == member.id
            owner = member


# Limits on guessing


def test_attempts_are_limited_for_each_account(owner, friend, db):
    invitation = owner.invite(owner.create())
    guesses = [friend.request("POST", "/join", {"code": f"guess{n}"}) for n in range(10)]
    assert {guess.status_code for guess in guesses} == {404}
    limited = friend.request("POST", "/join", {"code": invitation["code"]})
    assert limited.status_code == 429
    assert 0 < int(limited.headers["retry-after"]) <= 900
    assert friend.groups() == {}
    # Other people are not affected, and the limit ends.
    assert owner.join(invitation) == 200
    db.execute(
        "update private.group_join_attempts set window_start = window_start - interval '15 minutes'"
    )
    assert friend.join(invitation) == 200


def test_simultaneous_attempts_cannot_exceed_the_limit(friend):
    results = run_together([lambda: friend.direct("join_group", p_secret_digest="0" * 64)] * 16)
    assert {response.status_code for response in results} == {204}
    result = friend.direct("join_group_result", p_secret_digest="0" * 64).json()
    assert result["status"] == "throttled"


def test_a_direct_caller_cannot_learn_an_outcome_without_being_counted(owner, friend, auth, db):
    """The Data API undoes a call when its result cannot be delivered as asked."""
    group = owner.create()
    invitation = owner.invite(group)
    good, bad = digest(invitation["link_secret"]), "0" * 64
    tricks = [
        ("", {"Prefer": "tx=rollback"}),
        ("", {"Accept": "application/vnd.pgrst.object+json"}),
        ("?select=pgrst_scalar::int", {}),
        ("?select=pgrst_scalar::text::int", {}),
        ("?select=pgrst_scalar->>status::int", {}),
        ("?pgrst_scalar=eq.1", {}),
        ("?status=eq.joined", {"Accept": "application/vnd.pgrst.object+json"}),
        ("?limit=0", {}),
        ("?offset=5", {"Prefer": "count=exact"}),
        ("", {"Prefer": "handling=strict,max-affected=0"}),
    ]
    for query, headers in tricks:
        seen = []
        for secret in (good, bad):
            db.execute("delete from private.group_join_attempts")
            db.execute("delete from public.group_memberships where user_id = %s", (friend.id,))
            body = {"p_secret_digest": secret}
            path = f"rpc/join_group{query}"
            answer = auth.rest("POST", path, session=friend.session, body=body, headers=headers)
            seen.append((answer.status_code, answer.text))
        assert seen[0] == seen[1], (query, headers)


def test_the_outcome_can_be_read_only_by_the_person_who_tried(owner, friend):
    invitation = owner.invite(owner.create())
    secret = digest(invitation["link_secret"])
    friend.direct("join_group", p_secret_digest=secret)
    mine = friend.direct("join_group_result", p_secret_digest=secret).json()
    assert mine["status"] == "joined"
    assert owner.direct("join_group_result", p_secret_digest=secret).json() is None


# Access without the backend


def test_the_tables_cannot_be_reached_directly(owner, friend, auth):
    friend.join(owner.invite(owner.create()))
    tables = ["groups", "group_memberships"]
    for table in tables:
        for method, body in (("GET", None), ("POST", {}), ("PATCH", {}), ("DELETE", None)):
            path = f"{table}?id=not.is.null"
            response = auth.rest(method, path, session=owner.session, body=body)
            assert (response.status_code, response.json()["code"]) == (403, "42501"), table
            assert auth.rest(method, path, body=body).status_code == 401, table
    for table in ("group_invitations", "group_removals", "group_join_attempts"):
        for headers in ({}, {"Accept-Profile": "private"}):
            response = auth.rest("GET", table, session=owner.session, headers=headers)
            assert response.status_code in (404, 406), table


def test_signed_out_and_unverified_people_cannot_call_anything(owner, auth, db):
    group = owner.create()
    owner.invite(group)

    def calls():
        for function, arguments in FUNCTIONS.items():
            yield function, {k: group if v is None else v for k, v in arguments.items()}

    for function, body in calls():
        assert auth.rest("POST", f"rpc/{function}", body=body).status_code == 401, function
    db.execute("update auth.users set email_confirmed_at = null where id = %s", (owner.id,))
    for function, body in calls():
        response = owner.direct(function, **body)
        assert (response.status_code, response.json()["code"]) == (403, "42501"), function
    assert owner.request("GET", "").status_code == 403
    assert db.value("select count(*) from public.groups") == 1


def test_direct_calls_follow_the_same_rules(owner, friend):
    group = owner.create()
    invitation = owner.invite(group)
    arguments = {"p_group_id": group, "p_membership_id": owner.membership(group)}
    invitation_arguments = {"p_group_id": group, "p_invitation_id": invitation["id"]}
    calls = [
        ("delete_group", {"p_group_id": group}),
        ("remove_group_member", arguments),
        ("transfer_group", arguments),
        ("create_group_invitation", {"p_group_id": group}),
        ("list_group_invitations", {"p_group_id": group}),
        ("revoke_group_invitation", invitation_arguments),
    ]
    assert friend.direct("list_group_members", p_group_id=group).status_code == 404
    for function, body in calls:
        assert friend.direct(function, **body).status_code == 404, function
    friend.join(invitation)
    arguments["p_membership_id"] = friend.membership(group)
    for function, body in calls:
        assert friend.direct(function, **body).status_code == 403, function
    assert len(owner.members(group)) == 2


def test_listing_invitations_never_shows_secrets(owner):
    group = owner.create()
    invitation = owner.invite(group)
    listed = owner.direct("list_group_invitations", p_group_id=group).text
    code = invitation["code"].replace("-", "")
    for secret in (code, invitation["code"], invitation["link_secret"]):
        assert secret not in listed and digest(secret) not in listed


def test_invitation_secrets_are_not_stored_or_logged(
    owner, friend, backend, stack, http, db, caplog
):
    caplog.set_level(logging.DEBUG)
    group = owner.create()
    created = owner.request("POST", f"/{group}/invitations", {})
    assert created.headers["cache-control"] == "no-store"
    invitation = created.json()
    owner.revoke(group, owner.invite(group))
    # Success, a repeat, a refusal, invalid input and the limit, in both formats.
    for by in ("code", "link_secret"):
        friend.join(invitation, by)
        friend.leave(group)
        friend.request("POST", "/join", {by: invitation[by], "extra": 1})
    db.execute("update private.group_join_attempts set attempts = 10")
    assert friend.join(invitation) == 429
    db.execute("delete from private.group_join_attempts")
    owner.revoke(group, invitation)
    assert friend.join(invitation) == 404

    code = invitation["code"].replace("-", "")
    sent, logs = "\n".join(backend.sent), "\n".join(caplog.messages)
    assert "rpc/join_group" in sent and "join: joined" in logs
    for secret in (code, invitation["code"], invitation["link_secret"]):
        assert secret not in sent, "secret sent to Supabase"
        assert secret not in logs, "secret in application logs"
    assert json.dumps(owner.id) not in logs
    for secret in (code, invitation["link_secret"]):
        assert leak_scan.locations(secret, stack, http) == set()
