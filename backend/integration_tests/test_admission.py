"""Who can get an account. Calls Auth and the database directly, without the backend's help."""

import re
import subprocess
import sys
import time
import uuid
from concurrent.futures import ThreadPoolExecutor

import local_db
import psycopg
import pytest
from support import new_email, run_together, with_ticket

MIGRATION = next((local_db.ROOT / "supabase/migrations").glob("*_admission.sql"))
LOCK = "from private.registration_capacity c for update;"


def assert_rejected(response):
    """Rejected, without telling the caller why or exposing internals."""
    assert response.status_code == 500
    body = response.text.lower()
    assert not [word for word in ("admission", "ticket", "capacity", "wb00") if word in body]


def insert_account(connection, email, ticket):
    """The same insert Auth makes, in a transaction whose timing the test controls."""
    # is_sso_user skips the unique-email index, so only the admission check can stop a duplicate.
    connection.execute(
        "insert into auth.users (id, aud, role, email, is_sso_user, raw_user_meta_data)"
        " values (%s, 'authenticated', 'authenticated', %s, true,"
        " jsonb_build_object('admission_ticket', %s::text))",
        (uuid.uuid4(), email, ticket),
    )


def attempt(admission, email, ticket):
    try:
        with admission.db.new_connection() as connection:
            insert_account(connection, email, ticket)
        return "created"
    except psycopg.Error as error:
        return error.sqlstate


# Tickets


def test_a_valid_ticket_creates_one_account_and_consumes_the_invitation(auth, admission):
    user = auth.verified_user()
    redeemed_by = admission.db.value(
        "select redeemed_user_id from private.app_invitations where email = %s", (user.email,)
    )
    assert str(redeemed_by) == user.user_id


@pytest.mark.parametrize("data", [None, {}, {"admission_ticket": ""}, {"admission_ticket": None}])
def test_direct_signup_without_a_ticket_is_rejected(auth, admission, data):
    email, _ = admission.invited()
    assert_rejected(auth.signup(email, data=data))
    assert admission.accounts(email) == 0
    assert admission.is_unused(email)


def test_every_other_way_of_creating_an_account_is_rejected_too(auth, admission):
    creators = [auth.admin_create, auth.admin_invite, auth.admin_generate_link]
    for create in creators:
        email, _ = admission.invited("no-ticket")
        assert create(email).status_code >= 400
        assert admission.accounts(email) == 0
    for path in ("/otp", "/magiclink"):
        email, _ = admission.invited("no-ticket")
        assert auth.public(path, {"email": email}).status_code >= 400
        assert admission.accounts(email) == 0
    assert auth.public("/signup", {}).status_code >= 400  # an anonymous sign-in
    admission.set_free_places(0)
    for create in creators:
        email, ticket = admission.invited_at_capacity()
        assert create(email, with_ticket(ticket)).status_code >= 400
        assert admission.accounts(email) == 0
        assert admission.is_unused(email)
    # The same call works once there is room, so the rejections above were about capacity.
    admission.set_free_places(1)
    assert auth.admin_create(email, with_ticket(ticket)).status_code == 200


def test_a_modified_ticket_is_rejected(auth, admission):
    email, ticket = admission.invited()
    changed = ("A" if ticket[0] != "A" else "B") + ticket[1:]
    for bad in (changed, ticket + "x", ticket[:-1], ticket.swapcase()):
        assert_rejected(auth.signup(email, data=with_ticket(bad)))
    assert admission.is_unused(email)
    assert auth.signup(email, data=with_ticket(ticket)).status_code == 200


def test_a_ticket_for_another_email_is_rejected_and_stays_valid_for_its_owner(auth, admission):
    email, ticket = admission.invited()
    thief = new_email("thief")
    assert_rejected(auth.signup(thief, data=with_ticket(ticket)))
    assert admission.accounts(thief) == 0
    assert admission.is_unused(email)
    assert auth.signup(email, data=with_ticket(ticket)).status_code == 200


def test_an_expired_ticket_is_rejected_and_the_invitation_can_be_retried(auth, admission):
    email = new_email()
    secret = admission.invite(email)
    ticket = admission.ticket(secret, email)
    lifetime = admission.db.value(
        "select extract(epoch from ticket_expires_at - clock_timestamp())"
        " from private.app_invitations where email = %s",
        (email,),
    )
    assert 280 < lifetime <= 300
    admission.db.execute(
        "update private.app_invitations set ticket_expires_at = clock_timestamp() where email = %s",
        (email,),
    )
    assert_rejected(auth.signup(email, data=with_ticket(ticket)))
    fresh = admission.ticket(secret, email)
    assert auth.signup(email, data=with_ticket(fresh)).status_code == 200


def test_only_the_latest_ticket_works(auth, admission):
    email = new_email()
    secret = admission.invite(email)
    earlier, latest = admission.ticket(secret, email), admission.ticket(secret, email)
    assert_rejected(auth.signup(email, data=with_ticket(earlier)))
    assert auth.signup(email, data=with_ticket(latest)).status_code == 200


def test_revoking_or_expiring_the_invitation_also_stops_its_ticket(auth, admission):
    revoked, ticket = admission.invited("revoked")
    assert admission.revoke(revoked) == 1
    assert_rejected(auth.signup(revoked, data=with_ticket(ticket)))
    expired, ticket = admission.invited("expired")
    admission.expire(expired)
    assert_rejected(auth.signup(expired, data=with_ticket(ticket)))
    assert admission.accounts(revoked, expired) == 0


# Invitations


def test_tickets_are_not_issued_for_unusable_invitations(admission):
    email = new_email()
    secret = admission.invite(email)
    assert admission.request_ticket(secret, new_email("other"))[0] == "unavailable"
    assert admission.request_ticket(secret + "x", email)[0] == "unavailable"
    assert admission.request_ticket(secret, email.upper())[0] == "issued"
    admission.revoke(email)
    assert admission.request_ticket(secret, email)[0] == "unavailable"
    old = new_email("old")
    secret = admission.invite(old)
    admission.expire(old)
    assert admission.request_ticket(secret, old)[0] == "unavailable"


def test_invitations_last_seven_days_and_a_new_one_replaces_the_old(admission):
    email = new_email()
    first = admission.invite(email)
    second = admission.invite(email)
    assert admission.request_ticket(first, email)[0] == "unavailable"
    assert admission.request_ticket(second, email)[0] == "issued"
    lifetime = "select extract(day from expires_at - created_at) from private.app_invitations"
    assert admission.db.value(f"{lifetime} where email = %s limit 1", (email,)) == 7


def test_a_used_invitation_stays_used_after_the_account_is_deleted(auth, admission):
    email = new_email()
    secret = admission.invite(email)
    ticket = admission.ticket(secret, email)
    assert auth.signup(email, data=with_ticket(ticket)).status_code == 200
    assert_rejected(auth.signup(new_email("other"), data=with_ticket(ticket)))
    admission.db.execute("delete from auth.users where email = %s", (email,))
    assert_rejected(auth.signup(email, data=with_ticket(ticket)))
    assert admission.request_ticket(secret, email)[0] == "unavailable"
    assert admission.revoke(email) == 0
    # A returning user needs a new invitation.
    again = admission.ticket(admission.invite(email), email)
    assert auth.signup(email, data=with_ticket(again)).status_code == 200


def test_the_operator_script_issues_and_revokes(admission):
    def run(*args):
        script = local_db.ROOT / "scripts/invitations.py"
        command = [sys.executable, str(script), *args]
        return subprocess.run(command, capture_output=True, text=True, env=local_db.child_env())

    email = new_email("o'brien")
    issued = run("issue", email)
    assert issued.returncode == 0, issued.stderr
    secret = issued.stdout.splitlines()[-1]
    assert admission.request_ticket(secret, email)[0] == "issued"
    assert run("revoke", email).stdout == "Open invitations revoked: 1\n"
    assert admission.request_ticket(secret, email)[0] == "unavailable"
    assert run("issue", "not-an-address").returncode != 0


# Capacity


def test_account_101_is_rejected_and_existing_users_can_still_sign_in(auth, admission):
    member = auth.verified_user("member")
    email, ticket = admission.invited("account-101")
    assert admission.db.value("select max_users from private.registration_capacity") == 100
    count = "select count(*) from auth.users"
    with admission.db.new_connection() as connection:
        for _ in range(100 - admission.db.value(count)):
            insert_account(connection, *admission.invited("filler"))
    assert admission.db.value(count) == 100

    assert_rejected(auth.signup(email, data=with_ticket(ticket)))
    assert admission.db.value(count) == 100
    assert admission.is_unused(email)
    assert auth.sign_in(member.email, member.password).status_code == 200

    # Deleting an account frees its place.
    admission.db.execute("delete from auth.users where id = %s", (member.user_id,))
    assert auth.signup(email, data=with_ticket(ticket)).status_code == 200


def test_the_limit_cannot_be_raised_above_100(admission):
    with pytest.raises(psycopg.errors.CheckViolation):
        admission.db.execute("update private.registration_capacity set max_users = 101")


def test_unverified_accounts_count_towards_the_limit(auth, admission):
    (first, first_ticket), (second, second_ticket) = admission.invited(), admission.invited()
    admission.set_free_places(1)
    assert auth.signup(first, data=with_ticket(first_ticket)).status_code == 200
    assert_rejected(auth.signup(second, data=with_ticket(second_ticket)))


def test_registration_stops_if_the_limit_is_missing(admission):
    email, ticket = admission.invited()
    with admission.db.new_connection() as connection:
        connection.execute("delete from private.registration_capacity")
        with pytest.raises(psycopg.Error) as error:
            insert_account(connection, email, ticket)
        connection.rollback()
    assert error.value.sqlstate == "WB001"


# Concurrency and atomicity


def test_concurrent_signups_for_the_last_place_create_exactly_one_account(auth, admission):
    people = [admission.invited(f"racer{n}") for n in range(12)]
    admission.set_free_places(1)
    responses = run_together(
        [lambda e=e, t=t: auth.signup(e, data=with_ticket(t)) for e, t in people]
    )
    assert sorted(r.status_code for r in responses) == [200] + [500] * 11
    assert admission.accounts(*[email for email, _ in people]) == 1
    # Everyone who lost still has a usable invitation.
    assert sum(admission.is_unused(email) for email, _ in people) == 11


def test_concurrent_use_of_one_ticket_creates_exactly_one_account(auth, admission):
    email, ticket = admission.invited()
    run_together([lambda: auth.signup(email, data=with_ticket(ticket))] * 12)
    assert admission.accounts(email) == 1


def test_one_invitation_admits_one_account_without_help_from_unique_emails(admission):
    email, ticket = admission.invited()
    results = run_together([lambda: attempt(admission, email, ticket)] * 12)
    assert sorted(results) == ["WB002"] * 11 + ["created"]
    assert admission.accounts(email) == 1


def test_a_failure_after_admission_rolls_everything_back(auth, admission):
    email, ticket = admission.invited()
    admission.db.execute(
        "create function public.forced_failure() returns trigger language plpgsql as"
        " $$ begin raise exception 'forced test failure'; end; $$;"
        "create trigger zz_fail after insert on auth.users"
        " for each row execute function public.forced_failure();"
    )
    try:
        assert_rejected(auth.signup(email, data=with_ticket(ticket)))
    finally:
        admission.db.execute("drop function public.forced_failure() cascade")
    assert admission.accounts(email) == 0
    assert admission.is_unused(email)
    assert auth.signup(email, data=with_ticket(ticket)).status_code == 200


def race_for_last_place(admission, finish_first):
    """Hold one admission open, start a second, then finish the first. Returns what happened."""
    admission.set_free_places(2)
    first, second = admission.invited("first"), admission.invited("second")
    admission.set_free_places(1)
    with (
        admission.db.new_connection() as one,
        admission.db.new_connection() as two,
        ThreadPoolExecutor(max_workers=1) as pool,
    ):
        insert_account(one, *first)
        pending = pool.submit(insert_account, two, *second)
        waiting = False
        deadline = time.monotonic() + 3
        while not (waiting or pending.done()) and time.monotonic() < deadline:
            waiting = admission.db.value(
                "select exists (select 1 from pg_locks where pid = %s and not granted)",
                (two.info.backend_pid,),
            )
        getattr(one, finish_first)()
        try:
            pending.result(timeout=10)
            two.commit()
            outcome = "created"
        except psycopg.Error as error:
            outcome = error.sqlstate
    return waiting, outcome, admission.accounts(first[0], second[0])


def test_a_second_admission_waits_for_the_first_to_commit_or_roll_back(admission):
    assert race_for_last_place(admission, "commit") == (True, "WB001", 1)
    assert race_for_last_place(admission, "rollback") == (True, "created", 1)


def test_control_without_the_lock_the_limit_is_exceeded(admission):
    """Shows that the lock is what enforces the limit, and that the race above is a real one."""
    source = MIGRATION.read_text(encoding="utf-8")
    start = source.index("create function private.admit_account()")
    original = source[start : source.index("create trigger workout_buddys_admit_account")]
    original = original.replace("create", "create or replace", 1)
    assert LOCK in original
    admission.db.execute(original.replace(LOCK, LOCK.replace(" for update", "")))
    try:
        assert race_for_last_place(admission, "commit") == (False, "created", 2)
    finally:
        admission.db.execute(original)
    assert race_for_last_place(admission, "commit") == (True, "WB001", 1)


@pytest.mark.parametrize("level", ["REPEATABLE_READ", "SERIALIZABLE"])
def test_isolation_levels_that_could_miss_other_admissions_are_refused(admission, level):
    email, ticket = admission.invited()
    with admission.db.new_connection() as connection:
        connection.isolation_level = psycopg.IsolationLevel[level]
        with pytest.raises(psycopg.Error) as error:
            insert_account(connection, email, ticket)
        connection.rollback()
    assert error.value.sqlstate == "WB003"


# Trigger order


def test_admission_does_not_depend_on_trigger_order(auth, admission):
    """Exactly these triggers exist, and only one of ours runs when an account is inserted."""
    rows = admission.db.execute(
        "select c.relname, t.tgname, pg_get_triggerdef(t.oid) from pg_trigger t"
        " join pg_class c on c.oid = t.tgrelid join pg_namespace n on n.oid = c.relnamespace"
        " join pg_proc p on p.oid = t.tgfoid"
        " where n.nspname = 'auth' and p.pronamespace = 'private'::regnamespace"
        " and t.tgenabled = 'O'"
    ).fetchall()
    events = {
        (table, name): re.search(r"BEFORE ([A-Z ]+?) ON", text)[1] for table, name, text in rows
    }
    assert events == {
        ("users", "workout_buddys_admit_account"): "INSERT",
        ("users", "workout_buddys_strip_ticket"): "UPDATE",
        # Not about admission: see docs/groups.md.
        ("users", "workout_buddys_keep_group_owners"): "UPDATE",
        ("identities", "workout_buddys_strip_ticket"): "INSERT OR UPDATE",
    }
    # A trigger that sorts before admission cannot let an account in without a ticket.
    admission.db.execute(
        "create function public.early() returns trigger language plpgsql as"
        " $$ begin new.raw_user_meta_data := '{}'; return new; end; $$;"
        "create trigger aaa_early before insert on auth.users"
        " for each row execute function public.early();"
    )
    try:
        email, ticket = admission.invited()
        assert_rejected(auth.signup(email, data=with_ticket(ticket)))
        assert admission.is_unused(email)
    finally:
        admission.db.execute("drop function public.early() cascade")


# A ticket is not an authorization


def test_a_ticket_and_user_metadata_grant_no_access(auth, admission):
    email, ticket = admission.invited()
    assert auth.rest("GET", "profiles", bearer=ticket).status_code == 401
    user, other = auth.verified_user(), auth.verified_user("other")
    assert auth.rest("POST", "profiles", session=other, body={"id": other.user_id}).is_success
    claims = {"role": "service_role", "admin": True, "sub": other.user_id, **with_ticket(ticket)}
    assert auth.update_user(user, {"data": claims}).status_code == 200
    token = auth.sign_in(user.email, user.password).json()["access_token"]
    assert auth.rest("GET", "profiles", bearer=token).json() == []


def test_admission_records_are_not_reachable_through_the_data_api(auth, admission):
    user = auth.verified_user()
    for table in ("app_invitations", "registration_capacity"):
        for session in (user, None):
            for headers in ({}, {"Accept-Profile": "private"}):
                response = auth.rest("GET", table, session=session, headers=headers)
                assert response.status_code in (401, 403, 404, 406)
    call = {"p_email": user.email, "p_secret_digest": "0" * 64, "p_ticket_digest": "0" * 64}
    rpc = "rpc/issue_admission_ticket"
    assert auth.rest("POST", rpc, session=user, body=call).status_code == 403
    assert auth.rest("POST", rpc, body=call).json() == "unavailable"
    for function in ("issue_app_invitation", "revoke_app_invitation", "is_verified_user"):
        for headers in ({}, {"Content-Profile": "private"}):
            response = auth.rest("POST", f"rpc/{function}", session=user, body={}, headers=headers)
            assert response.status_code in (404, 406)
