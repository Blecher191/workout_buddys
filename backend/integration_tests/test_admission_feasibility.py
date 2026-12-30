"""Feasibility of ticket-based admission (issue #11). Exercises a prototype, not product code.

`Backend` stands in for the future registration endpoint. It is the only thing that ever sees the
raw invitation secret, and it passes on nothing but digests and a random, unrelated ticket.
"""

import hashlib
import logging
import secrets
import time
import uuid
from concurrent.futures import ThreadPoolExecutor

import leak_scan
import local_db
import psycopg
import pytest
from support import FIXTURES, new_email, run_together

LOG = logging.getLogger("admission_backend")
PROTOTYPE = (FIXTURES / "admission_prototype.sql").read_text(encoding="utf-8")
LOCK = "perform pg_catalog.pg_advisory_xact_lock(pg_catalog.hashtext('admission_prototype'));"


def digest(value: str) -> bytes:
    return hashlib.sha256(value.encode()).digest()


class Backend:
    def __init__(self, db):
        self.db = db
        self.secrets: list[str] = []

    def set_free_places(self, places):
        self.db.execute(
            "update admission_prototype.capacity set max_users ="
            " (select count(*) from auth.users where deleted_at is null) + %s",
            (places,),
        )

    def invite(self, email, expires_in="7 days"):
        secret = local_db.CANARY_PREFIX + secrets.token_urlsafe(32)
        self.secrets.append(secret)
        self.db.execute(
            "insert into admission_prototype.invitations (email, secret_digest, expires_at)"
            " values (%s, %s, clock_timestamp() + %s::interval)",
            (email.lower(), digest(secret), expires_in),
        )
        LOG.info("invitation created")
        return secret

    def issue_ticket(self, secret, email, ttl="5 minutes"):
        ticket = secrets.token_urlsafe(32)
        issued = self.db.value(
            "select admission_prototype.issue_ticket(%s, %s, %s, %s::interval)",
            (digest(secret), email, digest(ticket), ttl),
        )
        LOG.info("ticket issued" if issued else "ticket refused")
        return ticket if issued else None

    def invited(self, label="invitee"):
        """An email address and a valid ticket for it."""
        email = new_email(label)
        return email, self.issue_ticket(self.invite(email), email)

    def revoke(self, email):
        self.db.execute(
            "update admission_prototype.invitations set revoked_at = clock_timestamp()"
            " where email = %s",
            (email,),
        )

    def accounts(self, *emails):
        return self.db.value(
            "select count(*) from auth.users where email = any(%s)", (list(emails),)
        )

    def is_unused(self, email):
        """Neither the invitation nor any of its tickets has been consumed."""
        return self.db.value(
            "select bool_and(i.redeemed_at is null and t.consumed_at is null)"
            " from admission_prototype.invitations i"
            " join admission_prototype.tickets t on t.invitation_id = i.id where i.email = %s",
            (email,),
        )


@pytest.fixture
def backend(db, auth):
    db.execute("drop schema if exists admission_prototype cascade")
    db.execute(PROTOTYPE)
    db.execute("insert into admission_prototype.capacity (max_users) values (100)")
    yield Backend(db)
    db.execute("drop schema if exists admission_prototype cascade")


def with_ticket(ticket):
    return {"admission_ticket": ticket}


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


# Admission rules


def test_a_valid_ticket_creates_one_account_and_consumes_the_invitation(auth, backend):
    email, ticket = backend.invited()
    user = auth.verified_user(email=email, data=with_ticket(ticket))
    redeemed_by = backend.db.value(
        "select redeemed_user_id from admission_prototype.invitations where email = %s", (email,)
    )
    assert str(redeemed_by) == user.user_id


@pytest.mark.parametrize("data", [None, {}, {"admission_ticket": ""}, {"admission_ticket": None}])
def test_signup_without_a_ticket_is_rejected(auth, backend, data):
    email, _ = backend.invited()
    assert_rejected(auth.signup(email, data=data))
    assert backend.accounts(email) == 0


def test_a_modified_ticket_is_rejected(auth, backend):
    email, ticket = backend.invited()
    changed = ("A" if ticket[0] != "A" else "B") + ticket[1:]
    for bad in (changed, ticket + "x", ticket[:-1], ticket.swapcase()):
        assert_rejected(auth.signup(email, data=with_ticket(bad)))
    assert backend.is_unused(email)
    assert auth.signup(email, data=with_ticket(ticket)).status_code == 200


def test_a_ticket_for_another_email_is_rejected_and_stays_valid_for_its_owner(auth, backend):
    email, ticket = backend.invited()
    thief = new_email("thief")
    assert_rejected(auth.signup(thief, data=with_ticket(ticket)))
    assert backend.accounts(thief) == 0
    assert backend.is_unused(email)
    assert auth.signup(email, data=with_ticket(ticket)).status_code == 200


def test_an_expired_ticket_is_rejected_and_the_invitation_can_be_retried(auth, backend):
    email = new_email()
    secret = backend.invite(email)
    ticket = backend.issue_ticket(secret, email, ttl="50 milliseconds")
    time.sleep(0.2)
    assert_rejected(auth.signup(email, data=with_ticket(ticket)))
    fresh = backend.issue_ticket(secret, email)
    assert auth.signup(email, data=with_ticket(fresh)).status_code == 200


def test_revoking_or_expiring_the_invitation_also_stops_issued_tickets(auth, backend):
    revoked, ticket = backend.invited("revoked")
    backend.revoke(revoked)
    assert_rejected(auth.signup(revoked, data=with_ticket(ticket)))

    expired, ticket = backend.invited("expired")
    backend.db.execute(
        "update admission_prototype.invitations set expires_at = clock_timestamp()"
        " where email = %s",
        (expired,),
    )
    assert_rejected(auth.signup(expired, data=with_ticket(ticket)))
    assert backend.accounts(revoked, expired) == 0


def test_tickets_are_not_issued_for_unusable_invitations(backend):
    email = new_email()
    secret = backend.invite(email)
    assert backend.issue_ticket(secret, new_email("other")) is None
    assert backend.issue_ticket(secret + "x", email) is None
    backend.revoke(email)
    assert backend.issue_ticket(secret, email) is None
    old = new_email("old")
    assert backend.issue_ticket(backend.invite(old, expires_in="-1 second"), old) is None


def test_a_used_ticket_and_invitation_stay_used_after_the_account_is_deleted(auth, backend):
    email = new_email()
    secret = backend.invite(email)
    ticket, spare = backend.issue_ticket(secret, email), backend.issue_ticket(secret, email)
    assert auth.signup(email, data=with_ticket(ticket)).status_code == 200
    assert_rejected(auth.signup(new_email("other"), data=with_ticket(ticket)))
    backend.db.execute("delete from auth.users where email = %s", (email,))
    assert_rejected(auth.signup(email, data=with_ticket(ticket)))
    assert_rejected(auth.signup(email, data=with_ticket(spare)))
    assert backend.issue_ticket(secret, email) is None
    # A returning user needs a new invitation.
    again = backend.issue_ticket(backend.invite(email), email)
    assert auth.signup(email, data=with_ticket(again)).status_code == 200


# Capacity


def test_concurrent_signups_for_the_last_place_create_exactly_one_account(auth, backend):
    people = [backend.invited(f"racer{n}") for n in range(12)]
    backend.set_free_places(1)
    responses = run_together(
        [lambda e=e, t=t: auth.signup(e, data=with_ticket(t)) for e, t in people]
    )
    assert sorted(r.status_code for r in responses) == [200] + [500] * 11
    assert backend.accounts(*[email for email, _ in people]) == 1
    # Everyone who lost still has a usable invitation.
    assert sum(backend.is_unused(email) for email, _ in people) == 11


def test_privileged_creation_cannot_exceed_capacity_or_skip_the_ticket(auth, backend):
    creators = [auth.admin_create, auth.admin_invite, auth.admin_generate_link]
    for create in creators:
        email, _ = backend.invited("no-ticket")
        assert create(email).status_code >= 400
        assert backend.accounts(email) == 0
    backend.set_free_places(0)
    for create in creators:
        email, ticket = backend.invited("full")
        assert create(email, with_ticket(ticket)).status_code >= 400
        assert backend.accounts(email) == 0
        assert backend.is_unused(email)
    # The same call works once there is room, so the rejections above were about capacity.
    backend.set_free_places(1)
    assert auth.admin_create(email, with_ticket(ticket)).status_code == 200


def test_existing_users_can_sign_in_at_capacity(auth, backend):
    email, ticket = backend.invited()
    user = auth.verified_user(email=email, data=with_ticket(ticket))
    backend.set_free_places(0)
    assert auth.sign_in(user.email, user.password).status_code == 200


def test_deleting_an_account_frees_its_place(auth, backend):
    first, second = backend.invited("first"), backend.invited("second")
    backend.set_free_places(1)
    assert auth.signup(first[0], data=with_ticket(first[1])).status_code == 200
    assert_rejected(auth.signup(second[0], data=with_ticket(second[1])))
    backend.db.execute("delete from auth.users where email = %s", (first[0],))
    assert auth.signup(second[0], data=with_ticket(second[1])).status_code == 200


# Atomicity


def test_concurrent_use_of_one_ticket_creates_exactly_one_account(auth, backend):
    email, ticket = backend.invited()
    run_together([lambda: auth.signup(email, data=with_ticket(ticket))] * 12)
    assert backend.accounts(email) == 1


def test_tickets_from_one_invitation_admit_one_account_without_help_from_unique_emails(backend):
    email = new_email()
    secret = backend.invite(email)
    tickets = [backend.issue_ticket(secret, email) for _ in range(6)] * 2

    def attempt(ticket):
        try:
            with backend.db.new_connection() as connection:
                insert_account(connection, email, ticket)
            return "created"
        except psycopg.Error as error:
            return error.sqlstate

    results = run_together([lambda t=t: attempt(t) for t in tickets])
    assert sorted(results) == ["WB002"] * 11 + ["created"]
    assert backend.accounts(email) == 1


def test_a_failure_after_admission_rolls_everything_back(auth, backend):
    email, ticket = backend.invited()
    backend.db.execute(
        "create function admission_prototype.fail() returns trigger language plpgsql as"
        " $$ begin raise exception 'forced test failure'; end; $$;"
        "grant execute on function admission_prototype.fail() to supabase_auth_admin;"
        "create trigger zz_fail after insert on auth.users"
        " for each row execute function admission_prototype.fail();"
    )
    assert_rejected(auth.signup(email, data=with_ticket(ticket)))
    assert backend.accounts(email) == 0
    assert backend.is_unused(email)
    backend.db.execute("drop trigger zz_fail on auth.users")
    assert auth.signup(email, data=with_ticket(ticket)).status_code == 200


def race_for_last_place(backend, finish_first):
    """Hold one admission open, start a second, then finish the first. Returns what happened."""
    first, second = backend.invited("first"), backend.invited("second")
    backend.set_free_places(1)
    with (
        backend.db.new_connection() as one,
        backend.db.new_connection() as two,
        ThreadPoolExecutor(max_workers=1) as pool,
    ):
        insert_account(one, *first)
        pending = pool.submit(insert_account, two, *second)
        waiting = False
        deadline = time.monotonic() + 3
        while not (waiting or pending.done()) and time.monotonic() < deadline:
            waiting = backend.db.value(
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
    return waiting, outcome, backend.accounts(first[0], second[0])


def test_a_second_admission_waits_for_the_first_to_commit_or_roll_back(backend):
    assert race_for_last_place(backend, "commit") == (True, "WB001", 1)
    assert race_for_last_place(backend, "rollback") == (True, "created", 1)


def test_control_without_the_lock_the_limit_is_exceeded(backend):
    """Shows that the lock is what enforces the limit, and that the race above is a real one."""
    assert LOCK in PROTOTYPE
    start = PROTOTYPE.index("create function admission_prototype.admit()")
    end = PROTOTYPE.index("create trigger admission_prototype_admit")
    unlocked = PROTOTYPE[start:end].replace(LOCK, "").replace("create", "create or replace", 1)
    backend.db.execute(unlocked)
    assert race_for_last_place(backend, "commit") == (False, "created", 2)


# A ticket is not an authorization


def test_a_ticket_grants_no_access(auth, backend, notes):
    email, ticket = backend.invited()
    assert auth.rest("GET", notes, bearer=ticket).status_code == 401
    user = auth.verified_user(email=email, data=with_ticket(ticket))
    other_email, other_ticket = backend.invited("other")
    other = auth.verified_user(email=other_email, data=with_ticket(other_ticket))
    auth.rest("POST", notes, session=other, body={"body": "private"})
    assert auth.rest("GET", notes, session=user).json() == []

    # Users can write anything into their own metadata. It must not change what they can reach.
    claims = {"role": "service_role", "admin": True, "sub": other.user_id, **with_ticket(ticket)}
    assert auth.update_own_metadata(user, claims).status_code == 200
    user_again = auth.sign_in(user.email, user.password).json()["access_token"]
    assert auth.rest("GET", notes, bearer=user_again).json() == []


def test_admission_records_are_not_reachable_through_the_data_api(auth, backend):
    email, ticket = backend.invited()
    user = auth.verified_user(email=email, data=with_ticket(ticket))
    profile = {"Accept-Profile": "admission_prototype"}
    for table in ("invitations", "tickets", "capacity"):
        for session in (user, None):
            response = auth.rest("GET", table, session=session, headers=profile)
            assert response.status_code in (401, 403, 404, 406)
    for role in ("anon", "authenticated", "service_role"):
        assert not backend.db.value(
            "select has_schema_privilege(%s, 'admission_prototype', 'usage')", (role,)
        )


# Nothing secret is kept


def test_control_the_scan_finds_a_marker_sent_as_plain_metadata(auth, stack, http):
    """Without the prototype, signup metadata is stored in both records. Uses a harmless marker."""
    marker = "marker" + secrets.token_hex(16)
    assert auth.signup(new_email(), data={"marker": marker}).status_code == 200
    found = leak_scan.locations(marker, stack, http)
    assert {"table auth.users", "table auth.identities", "database files"} <= found


def test_no_raw_invitation_secret_is_sent_to_auth_stored_or_logged(
    auth, backend, stack, http, caplog
):
    caplog.set_level(logging.DEBUG)
    email = new_email()
    secret = backend.invite(email)
    ticket = backend.issue_ticket(secret, email)
    live = []

    def rejected(address, value):
        assert_rejected(auth.signup(address, data=with_ticket(value)))

    # Every rejection path, because errors are the likeliest way for a value to reach a log.
    rejected(new_email("wrong"), ticket)
    rejected(email, ticket + "x")
    expiring = backend.issue_ticket(secret, email, ttl="1 millisecond")
    time.sleep(0.05)
    rejected(email, expiring)
    revoked, revoked_ticket = backend.invited("revoked")
    backend.revoke(revoked)
    rejected(revoked, revoked_ticket)
    backend.set_free_places(0)
    rejected(email, ticket)
    live.append(ticket)
    backend.set_free_places(5)

    unspent = {"rejected but still valid ticket": leak_scan.locations(live[0], stack, http)}

    # Success, a repeated signup before confirmation, and reuse afterwards.
    assert auth.signup(email, data=with_ticket(ticket)).status_code == 200
    time.sleep(1.1)  # Auth allows one confirmation email per second.
    assert auth.signup(email, data=with_ticket(ticket)).status_code == 200
    auth.confirm_email(email)
    rejected(new_email("reuse"), ticket)

    assert len(backend.secrets) == 2
    for raw in backend.secrets:
        assert not [1 for request in auth.sent_to_auth if raw in request], "secret sent to Auth"
        assert raw not in caplog.text, "secret in application or test logs"
        assert leak_scan.locations(raw, stack, http) == set()

    # The ticket is allowed to remain once spent. The prototype removes it anyway.
    assert unspent == {"rejected but still valid ticket": set()}
    spent = leak_scan.locations(ticket, stack, http)
    assert not {place for place in spent if place.startswith(("table", "logs"))}


# Known limitation, recorded so that a change in Auth's behavior is noticed


def test_known_limitation_signup_reveals_whether_an_email_has_an_account(auth, backend):
    """Auth answers 200 for an address that already exists, before any insert or trigger runs."""
    email, ticket = backend.invited()
    member = auth.verified_user(email=email, data=with_ticket(ticket))
    assert auth.signup(member.email).status_code == 200
    assert_rejected(auth.signup(new_email("stranger")))
    # It reveals existence only: the existing account is untouched and no account is added.
    assert auth.sign_in(member.email, member.password).status_code == 200
