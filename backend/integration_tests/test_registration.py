"""Registration, sign-in and profiles through the FastAPI application and the real local stack."""

import logging
import os
import re
import secrets
import statistics
import threading
import time

import httpx2
import leak_scan
import pytest
import uvicorn
from support import new_email, run_together, with_ticket

PASSWORD = "synthetic-pass-1"
ACCEPTED = 202


@pytest.fixture
def register(backend, auth, admission):
    """Register, confirm by email and sign in through the backend."""

    def run(label="user"):
        email = new_email(label)
        response = backend.register(email, PASSWORD, admission.invite(email))
        assert response.status_code == ACCEPTED
        auth.confirm_email(email)
        response = backend.login(email, PASSWORD)
        assert response.status_code == 200
        return email, response.json()["access_token"]

    return run


@pytest.fixture
def people(auth, admission):
    """One address in each state that a caller must not be able to tell apart."""
    member = auth.verified_user("member")
    unverified, ticket = admission.invited("unverified")
    assert auth.signup(unverified, PASSWORD, with_ticket(ticket)).status_code == 200
    invited = new_email("invited")
    admission.invite(invited)
    revoked = new_email("revoked")
    admission.invite(revoked)
    admission.revoke(revoked)
    return {
        "member": member.email,
        "unverified": unverified,
        "invited": invited,
        "revoked": revoked,
        "unknown": new_email("unknown"),
    }


def visible(response):
    """Everything a caller can compare, apart from timing."""
    headers = {name: value for name, value in response.headers.items() if name != "date"}
    # The wait shrinks as the test runs, for every address alike.
    if "retry-after" in headers:
        assert response.status_code == 429
        assert int(headers.pop("retry-after")) > 200
    return response.status_code, response.text, headers


# Registration


def test_an_invited_person_registers_confirms_signs_in_and_gets_a_profile(
    backend, auth, admission, db
):
    email = new_email()
    invitation = admission.invite(email)
    assert backend.register(email.upper(), PASSWORD, invitation).status_code == ACCEPTED
    assert admission.accounts(email) == 1

    # No access before the email is confirmed.
    assert backend.login(email, PASSWORD).status_code == 401
    auth.confirm_email(email)
    session = backend.login(email, PASSWORD).json()
    assert set(session) == {"access_token", "token_type", "expires_in"}

    token = session["access_token"]
    created = backend.profile(token)
    assert created.status_code == 200
    assert created.json()["display_name"] is None
    assert backend.profile(token).json() == created.json()

    # Trying the used invitation again changes nothing.
    assert backend.register(email, "another-password", invitation).status_code == ACCEPTED
    assert admission.accounts(email) == 1
    assert backend.login(email, PASSWORD).status_code == 200
    assert db.value("select count(*) from public.profiles") == 1


def test_unusable_invitations_create_no_account_and_log_only_a_reason(backend, admission, caplog):
    caplog.set_level(logging.INFO)
    email = new_email("wrong")
    others = new_email("owner")
    invitation = admission.invite(others)
    assert backend.register(email, PASSWORD, invitation).status_code == ACCEPTED
    revoked = admission.invite(email)
    admission.revoke(email)
    assert backend.register(email, PASSWORD, revoked).status_code == ACCEPTED
    expired = admission.invite(email)
    admission.expire(email)
    assert backend.register(email, PASSWORD, expired).status_code == ACCEPTED
    assert caplog.messages.count("registration: invitation_rejected") == 3

    valid = admission.invite(email)
    admission.set_free_places(0)
    assert backend.register(email, PASSWORD, valid).status_code == ACCEPTED
    assert "registration: capacity_rejected" in caplog.messages
    assert admission.accounts(email, others) == 0

    # The failures above did not use up the valid invitation.
    admission.set_free_places(1)
    assert backend.register(email, PASSWORD, valid).status_code == ACCEPTED
    assert admission.accounts(email) == 1


def test_simultaneous_registrations_with_one_invitation_create_one_account(backend, admission):
    backend.lift_limits()
    email = new_email()
    invitation = admission.invite(email)
    responses = run_together([lambda: backend.register(email, PASSWORD, invitation)] * 8)
    assert {response.status_code for response in responses} == {ACCEPTED}
    assert admission.accounts(email) == 1


def test_simultaneous_registrations_for_the_last_place_create_one_account(backend, admission):
    backend.lift_limits()
    invited = [(email := new_email("racer"), admission.invite(email)) for _ in range(8)]
    admission.set_free_places(1)
    run_together([lambda e=e, i=i: backend.register(e, PASSWORD, i) for e, i in invited])
    assert admission.accounts(*[email for email, _ in invited]) == 1


# Profiles


def test_simultaneous_first_requests_create_one_profile(backend, register, db):
    _, token = register()
    responses = run_together([lambda: backend.profile(token)] * 8)
    assert {response.status_code for response in responses} == {200}
    assert len({response.text for response in responses}) == 1
    assert db.value("select count(*) from public.profiles") == 1


def test_users_change_only_their_own_profile(backend, register):
    (_, first), (_, second) = register("first"), register("second")
    before = backend.profile(second).json()
    changes = {"display_name": " Ada ", "timezone": "Europe/Madrid", "weight_unit": "lb"}
    changed = backend.profile(first, **changes)
    assert changed.status_code == 200
    assert changed.json()["display_name"] == "Ada"
    assert changed.json()["distance_unit"] == "km"
    assert backend.profile(first).json() == changed.json()
    assert backend.profile(first, id=before["id"]).status_code == 422
    assert backend.profile(second).json() == before
    assert backend.profile(first, timezone="Mars/Olympus").status_code == 422


@pytest.mark.parametrize("change", ["email_confirmed_at = null", "banned_until = now() + '1 hour'"])
def test_the_backend_refuses_accounts_that_are_no_longer_verified(backend, register, db, change):
    email, token = register()
    assert backend.profile(token).status_code == 200
    db.execute(f"update auth.users set {change} where email = %s", (email,))
    assert backend.profile(token).status_code == 403
    assert backend.profile(token, weight_unit="lb").status_code == 403
    assert backend.login(email, PASSWORD).status_code == 401


def test_a_deleted_account_has_no_access(backend, register, db):
    email, token = register()
    db.execute("delete from auth.users where email = %s", (email,))
    assert backend.profile(token).status_code == 403


# Privacy


@pytest.mark.parametrize("route", ["register", "resend", "login"])
def test_answers_do_not_depend_on_whether_an_account_exists(backend, people, route):
    """Same status, body, headers and limits, over enough requests to reach the limit."""
    call = {
        "register": lambda email: backend.register(email, PASSWORD, "not-an-invitation"),
        "resend": backend.resend,
        "login": lambda email: backend.login(email, "wrong-password"),
    }[route]
    repeats = 11 if route == "login" else 6
    backend.skip_login_wait()  # Timing has its own test.
    seen = {}
    for label, email in people.items():
        # A fresh client allowance for each address, as if each were tried from a new place.
        backend.reset_limits()
        seen[label] = [visible(call(email)) for _ in range(repeats)]
    assert seen["unknown"][0][0] == (401 if route == "login" else ACCEPTED)
    assert [status for status, _, _ in seen["unknown"]].count(429) == 1
    for label, answers in seen.items():
        assert answers == seen["unknown"], label


def test_an_unverified_account_looks_like_a_wrong_password(backend, people):
    with_right_password = visible(backend.login(people["unverified"], PASSWORD))
    assert with_right_password == visible(backend.login(people["unknown"], PASSWORD))


def test_timing_differences_are_small(backend_env, people):
    """Measured over HTTP on one reused connection. Results are printed for docs/accounts.md."""
    from app.limits import Throttle
    from app.main import create_app

    samples = int(os.environ.get("TIMING_SAMPLES", "5"))
    app = create_app()
    config = uvicorn.Config(app, port=0, log_level="error", access_log=False)
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run)
    thread.start()
    try:
        while not server.started:
            assert thread.is_alive()
            time.sleep(0.01)
        for name in ("email_by_client", "email_by_address", "login_by_client", "login_by_address"):
            setattr(app.state.accounts, name, Throttle(10_000, 3600))
        port = server.servers[0].sockets[0].getsockname()[1]
        with httpx2.Client(base_url=f"http://127.0.0.1:{port}", trust_env=False) as client:
            bodies = {
                "/auth/register": {"password": PASSWORD, "invitation": "not-an-invitation"},
                "/auth/resend-confirmation": {},
                "/auth/login": {"password": "wrong-password"},
            }
            for path, body in bodies.items():
                times = {label: [] for label in people}
                for _ in range(samples):
                    for label, email in people.items():
                        started = time.perf_counter()
                        client.post(path, json={"email": email, **body})
                        times[label].append((time.perf_counter() - started) * 1000)
                medians = {label: statistics.median(values) for label, values in times.items()}
                print(path, {label: f"{value:.1f} ms" for label, value in medians.items()})
                # Generous, because shared machines are noisy. An unhidden password check is ~80.
                assert max(medians.values()) - min(medians.values()) < 40
    finally:
        server.should_exit = True
        thread.join(timeout=30)


def test_no_secret_is_sent_to_supabase_stored_or_logged(
    backend, auth, admission, stack, http, caplog, monkeypatch
):
    caplog.set_level(logging.DEBUG)
    backend.lift_limits()
    tickets = []
    generate = secrets.token_urlsafe
    monkeypatch.setattr(
        "app.auth.secrets.token_urlsafe", lambda size: tickets.append(generate(size)) or tickets[-1]
    )
    email = new_email()
    invitation = admission.invite(email)

    # Every rejection path, because errors are the likeliest way for a value to reach a log.
    backend.register(new_email("wrong"), PASSWORD, invitation)
    backend.client.post(
        "/auth/register", json={"email": 1, "password": 2, "invitation": invitation}
    )
    invalid = backend.client.post(
        "/auth/register", json={"email": "x", "password": "short", "invitation": invitation}
    )
    assert invalid.status_code == 422
    assert invitation not in invalid.text and "short" not in invalid.text
    admission.set_free_places(0)
    backend.register(email, PASSWORD, invitation)
    admission.set_free_places(1)
    # A ticket that was issued but then rejected at sign-up, as when the last place goes meanwhile.
    late = admission.ticket(invitation, email)
    admission.set_free_places(0)
    assert auth.signup(email, data=with_ticket(late)).status_code == 500
    admission.set_free_places(1)

    # Success, then repeating it, before and after confirmation.
    backend.register(email, PASSWORD, invitation)
    assert admission.accounts(email) == 1
    backend.register(email, PASSWORD, invitation)
    auth.confirm_email(email)
    backend.register(email, PASSWORD, invitation)
    assert backend.login(email, PASSWORD).status_code == 200

    sent = "\n".join(backend.sent)
    assert "issue_admission_ticket" in sent and "/auth/v1/signup" in sent
    assert invitation not in sent, "invitation sent to Supabase"
    logs = "\n".join(caplog.messages)
    assert "registration: accepted" in logs
    for private in (invitation, PASSWORD, email, late, *tickets):
        assert private not in logs, "private value in application logs"
    assert leak_scan.locations(invitation, stack, http) == set()
    # Tickets are short-lived and useless once spent. They are kept out of tables and logs anyway.
    used = [ticket for ticket in tickets if ticket in sent]
    assert len(used) == 1
    for ticket in (late, *used):
        places = leak_scan.locations(ticket, stack, http)
        assert not {place for place in places if place.startswith(("table", "logs"))}


def test_control_the_scan_finds_metadata_that_is_not_removed(auth, stack, http):
    """Auth keeps other sign-up metadata, so an empty result above is not a broken scan."""
    user = auth.verified_user()
    marker = "marker" + secrets.token_hex(16)
    assert auth.update_user(user, {"data": {"marker": marker}}).status_code == 200
    assert {"table auth.users", "database files"} <= leak_scan.locations(marker, stack, http)


# Known limitation: issue #22


def test_known_limitation_direct_auth_calls_reveal_whether_an_account_exists(auth, people):
    """Recorded so that a change is noticed. Anyone can make these calls with the public key.

    The backend cannot prevent this. It must be resolved before real people join (issue #22).
    """

    def statuses(path, email, repeats=1, **extra):
        return [auth.public(path, {"email": email, **extra}).status_code for _ in range(repeats)]

    member, unverified, unknown = people["member"], people["unverified"], people["unknown"]
    assert statuses("/signup", member, password=PASSWORD) == [200]
    assert statuses("/signup", unknown, password=PASSWORD) == [500]
    assert statuses("/recover", member, 2) == [200, 429]
    assert statuses("/recover", unknown, 2) == [200, 200]
    time.sleep(1.1)  # Auth allows one email per second for each account.
    assert statuses("/otp", member) == [200]
    assert statuses("/otp", unknown) == [500]
    time.sleep(1.1)
    assert statuses("/otp", member, create_user=False) == [200]
    assert statuses("/otp", unknown, create_user=False) == [422]
    time.sleep(1.1)
    assert statuses("/magiclink", member) == [200]
    assert statuses("/magiclink", unknown) == [500]
    resend = {"type": "signup"}
    assert statuses("/resend", unverified, 2, **resend) == [200, 429]
    assert statuses("/resend", unknown, 2, **resend) == [200, 200]


def test_known_limitation_changing_email_reveals_whether_an_account_exists(auth, people):
    user = auth.verified_user()
    taken = auth.update_user(user, {"email": people["member"]})
    assert (taken.status_code, taken.json()["error_code"]) == (422, "email_exists")
    assert auth.update_user(user, {"email": people["unknown"]}).status_code == 200


def test_the_public_api_offers_no_other_account_routes(backend):
    paths = backend.client.get("/openapi.json").json()["paths"]
    assert {path for path in paths if re.match("/(auth|profile)", path)} == {
        *("/auth/register", "/auth/resend-confirmation", "/auth/login", "/profile"),
    }
