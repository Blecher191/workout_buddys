"""The account routes against a fake Supabase. Behavior with the real one is tested in
integration_tests."""

import asyncio
import json
import time

import httpx2
import jwt
import pytest
from fake_supabase import FakeSupabase, make_key
from fastapi.testclient import TestClient

from app.main import create_app

REGISTRATION = {
    "email": "person@example.test",
    "password": "synthetic-pass-1",
    "invitation": "synthetic-invitation",
}
TICKETS = "/rest/v1/rpc/issue_admission_ticket"
SIGNUP = "/auth/v1/signup"
LOGIN = "/auth/v1/token"
PROFILES = "/rest/v1/profiles"


@pytest.fixture
def supabase():
    return FakeSupabase()


@pytest.fixture
def client(supabase):
    with TestClient(create_app(supabase.transport())) as client:
        yield client


def drain(client):
    client.portal.call(client.app.state.accounts.jobs.drain)


def answer(status, body=None):
    return httpx2.Response(status, json=body)


# Registration


def test_registration_sends_only_digests_and_an_unrelated_ticket(client, supabase):
    supabase.answers = {TICKETS: answer(200, "issued"), SIGNUP: answer(200, {})}
    assert client.post("/auth/register", json=REGISTRATION).status_code == 202
    drain(client)
    assert supabase.paths() == [TICKETS, SIGNUP]
    assert all(REGISTRATION["invitation"].encode() not in r.content for r in supabase.requests)
    ticket = json.loads(supabase.requests[1].content)["data"]["admission_ticket"]
    assert ticket.encode() not in supabase.requests[0].content


def test_registration_answers_before_supabase_does(supabase):
    """So neither the answer nor its timing can depend on what Supabase says."""
    release = asyncio.Event()

    async def slow(request):
        await release.wait()
        return answer(200, "unavailable")

    supabase.answers = {TICKETS: slow}
    with TestClient(create_app(supabase.transport())) as client:
        assert client.post("/auth/register", json=REGISTRATION).status_code == 202
        # The same connection is free for the next request as well.
        assert client.get("/health").status_code == 200
        client.portal.call(release.set)


@pytest.mark.parametrize(
    ("answers", "message"),
    [
        ({TICKETS: answer(200, "unavailable")}, "registration: invitation_rejected"),
        ({TICKETS: answer(200, "full")}, "registration: capacity_rejected"),
        ({TICKETS: answer(500)}, "registration: ticket_error status=500"),
        (
            {TICKETS: answer(200, "issued"), SIGNUP: answer(500)},
            "registration: signup_failed status=500",
        ),
    ],
)
def test_every_outcome_gives_the_same_answer_and_a_private_reason(
    client, supabase, caplog, answers, message
):
    caplog.set_level("INFO")
    supabase.answers = answers
    response = client.post("/auth/register", json=REGISTRATION)
    drain(client)
    assert response.status_code == 202
    assert response.json()["detail"].startswith("If the details are valid")
    assert message in caplog.messages
    assert not [value for value in REGISTRATION.values() if value in caplog.text]


@pytest.mark.parametrize(
    "change",
    [
        {"email": "no-at-sign"},
        {"password": "short"},
        {"password": "é" * 37},
        {"invitation": ""},
        {"role": "admin"},
    ],
)
def test_invalid_input_is_refused_without_repeating_it(client, supabase, change):
    response = client.post("/auth/register", json={**REGISTRATION, **change})
    assert response.status_code == 422
    assert all(set(item) == {"type", "loc", "msg"} for item in response.json()["detail"])
    for value in {**REGISTRATION, **change}.values():
        assert not value or f'"{value}"' not in response.text
    assert supabase.requests == []


def test_registration_and_resending_share_a_limit(client, supabase):
    email = {"email": REGISTRATION["email"]}
    for _ in range(5):
        assert client.post("/auth/resend-confirmation", json=email).status_code == 202
    refused = client.post("/auth/register", json=REGISTRATION)
    assert refused.status_code == 429
    assert int(refused.headers["retry-after"]) > 0


def test_too_much_waiting_work_is_refused(client):
    client.app.state.accounts.jobs._limit = 0
    assert client.post("/auth/register", json=REGISTRATION).status_code == 503


# Sign-in


def login(client):
    return client.post("/auth/login", json={"email": "person@example.test", "password": "x"})


def test_login_returns_only_the_access_token(client, supabase):
    session = {"access_token": "a", "refresh_token": "r", "expires_in": 60, "user": {"id": "1"}}
    supabase.answers = {LOGIN: answer(200, session)}
    assert login(client).json() == {"access_token": "a", "token_type": "bearer", "expires_in": 60}


def test_login_hides_why_it_failed(client, supabase):
    texts = set()
    for code in ("invalid_credentials", "email_not_confirmed", "user_banned"):
        supabase.answers = {LOGIN: answer(400, {"error_code": code})}
        response = login(client)
        assert response.status_code == 401
        texts.add(response.text)
    assert len(texts) == 1


@pytest.mark.parametrize("status", [429, 500])
def test_provider_failures_are_not_reported_as_wrong_passwords(client, supabase, status):
    supabase.answers = {LOGIN: answer(status)}
    assert login(client).status_code == 503


def test_an_unreachable_provider_is_reported_as_unavailable(client, supabase, caplog):
    def fail(request):
        raise httpx2.ConnectError("person@example.test")

    supabase.answers = {LOGIN: fail}
    assert login(client).status_code == 503
    assert "person@example.test" not in caplog.text


@pytest.mark.parametrize("status", [200, 400, 500])
def test_every_login_takes_the_minimum_time(client, supabase, status):
    client.app.state.accounts.login_min_seconds = 0.2
    supabase.answers = {LOGIN: answer(status, {"access_token": "a", "expires_in": 60})}
    started = time.monotonic()
    login(client)
    assert time.monotonic() - started >= 0.2


# Access tokens


def profile(client, token):
    return client.get("/profile", headers={"Authorization": f"Bearer {token}"})


def test_a_valid_token_is_accepted(client, supabase):
    supabase.answers = {PROFILES: answer(200, [])}
    # Row-level security returned nothing, so the account is not verified.
    assert profile(client, supabase.token()).status_code == 403


@pytest.mark.parametrize(
    "claims",
    [
        {"exp": time.time() - 1},
        {"exp": None},
        {"iss": "https://other.example.test/auth/v1"},
        {"aud": "other"},
        {"aud": None},
        {"sub": None},
        {"sub": "not-a-uuid"},
        {"role": "anon"},
        {"role": "service_role"},
        {"is_anonymous": True},
    ],
)
def test_tokens_with_wrong_claims_are_denied(client, supabase, claims):
    response = profile(client, supabase.token(**claims))
    assert response.status_code == 401
    assert response.headers["www-authenticate"] == "Bearer"
    assert PROFILES not in supabase.paths()


def test_tokens_with_a_wrong_signature_are_denied(client, supabase):
    other, _ = make_key()
    secret = "synthetic-signing-key-of-32-bytes!"
    _, claims, _ = supabase.token().split(".")
    unsigned = f"{jwt.utils.base64url_encode(b'{"alg":"none","kid":"key-1"}').decode()}.{claims}."
    for token in (
        supabase.token(key=other),
        supabase.token(key=secret, algorithm="HS256"),
        unsigned,
        "not.a.token",
    ):
        assert profile(client, token).status_code == 401
    assert client.get("/profile").status_code == 401
    assert client.get("/profile", headers={"Authorization": "Basic eDp5"}).status_code == 401


def test_new_signing_keys_are_picked_up_but_unknown_ones_do_not_cause_repeated_requests(
    client, supabase
):
    supabase.answers = {PROFILES: answer(200, [])}
    assert profile(client, supabase.token()).status_code == 403
    new_key, jwk = make_key("key-2")
    for _ in range(5):
        assert profile(client, supabase.token(kid="made-up")).status_code == 401
    assert supabase.paths().count("/auth/v1/.well-known/jwks.json") == 1
    supabase.jwks.append(jwk)
    client.app.state.accounts.supabase._keys_fetched_at -= 11
    assert profile(client, supabase.token(key=new_key, kid="key-2")).status_code == 403


@pytest.mark.parametrize("jwks", [None, []])
def test_missing_signing_keys_are_an_outage_not_a_bad_token(client, supabase, jwks):
    supabase.jwks = jwks
    assert profile(client, supabase.token()).status_code == 503


@pytest.mark.parametrize(
    "response",
    [
        httpx2.Response(200, text="not json"),
        answer(200, []),
        answer(200, {}),
        answer(200, {"keys": ["key"]}),
        answer(200, {"keys": [{"kid": "key-1", "alg": "ES256", "kty": "EC", "crv": "P-256"}]}),
    ],
)
def test_malformed_signing_keys_are_an_outage_not_a_bad_token(client, supabase, response):
    supabase.jwks = None
    supabase.answers = {"/auth/v1/.well-known/jwks.json": response}
    assert profile(client, supabase.token()).status_code == 503


# Configuration


def test_account_routes_are_off_without_configuration(monkeypatch):
    from app.config import get_settings

    monkeypatch.setenv("SUPABASE_URL", "")
    get_settings.cache_clear()
    with TestClient(create_app()) as client:
        assert client.get("/health").status_code == 200
        assert client.post("/auth/register", json=REGISTRATION).status_code == 503
        assert client.get("/profile").status_code == 503
