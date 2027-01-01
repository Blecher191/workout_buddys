"""The group routes against a fake Supabase. The rules themselves live in the database and are
tested in integration_tests."""

import hashlib
import json
import uuid

import httpx2
import pytest
from fake_supabase import FakeSupabase
from fastapi.testclient import TestClient

from app.main import create_app

RPC = "/rest/v1/rpc/"
GROUP = str(uuid.uuid4())
JOINED = {"status": "joined", "group_id": GROUP}


@pytest.fixture
def supabase():
    return FakeSupabase()


@pytest.fixture
def client(supabase):
    with TestClient(create_app(supabase.transport())) as client:
        client.headers["Authorization"] = f"Bearer {supabase.token()}"
        yield client


def answers(supabase, function, status=200, body=None):
    response = httpx2.Response(status, json=body) if body is not None else httpx2.Response(204)
    supabase.answers[RPC + function] = response


def outcome(supabase, result):
    answers(supabase, "join_group")
    supabase.answers[RPC + "join_group_result"] = httpx2.Response(200, json=result)


def sent(supabase):
    return [json.loads(r.content) for r in supabase.requests if r.url.path.startswith(RPC)]


@pytest.mark.parametrize(
    "typed", ["0123-ABCD-1KMN", "0123abcd1kmn", " o123 abcd ikmn ", "O123-ABCD-LKMN"]
)
def test_codes_are_forgiving_and_only_a_digest_is_sent(client, supabase, caplog, typed):
    caplog.set_level("DEBUG")
    outcome(supabase, JOINED)
    response = client.post("/groups/join", json={"code": typed})
    assert (response.status_code, response.json()) == (200, {"group_id": GROUP})
    digest = hashlib.sha256(b"0123ABCD1KMN").hexdigest()
    assert sent(supabase) == [{"p_secret_digest": digest}] * 2
    assert "join: joined" in caplog.messages
    assert typed not in caplog.text and digest not in caplog.text


def test_link_secrets_are_used_exactly_as_given(client, supabase):
    outcome(supabase, JOINED)
    assert client.post("/groups/join", json={"link_secret": "lIo-_"}).status_code == 200
    assert sent(supabase)[0] == {"p_secret_digest": hashlib.sha256(b"lIo-_").hexdigest()}


@pytest.mark.parametrize(
    "body", [{}, {"code": "a", "link_secret": "b"}, {"code": "synthetic" * 20}, {"other": "a"}]
)
def test_joining_needs_exactly_one_secret_and_never_repeats_it(client, supabase, body):
    response = client.post("/groups/join", json=body)
    assert response.status_code == 422
    assert "synthetic" not in response.text
    assert sent(supabase) == []


def test_refusals_limits_and_unknown_outcomes(client, supabase):
    outcome(supabase, {"status": "unavailable"})
    assert client.post("/groups/join", json={"code": "a"}).status_code == 404
    outcome(supabase, {"status": "throttled", "retry_after": 42})
    limited = client.post("/groups/join", json={"code": "a"})
    assert (limited.status_code, limited.headers["retry-after"]) == (429, "42")
    outcome(supabase, None)
    assert client.post("/groups/join", json={"code": "a"}).status_code == 503


@pytest.mark.parametrize(
    ("status", "body", "expected"),
    [
        (403, {"code": "PT403", "message": "Only the owner."}, (403, "Only the owner.")),
        (404, {"code": "PT404", "message": "No such group."}, (404, "No such group.")),
        (409, {"code": "PT409", "message": "Transfer first."}, (409, "Transfer first.")),
        (401, {"code": "PGRST303", "message": "JWT expired"}, (401, "Sign in to continue.")),
        (403, {"code": "42501", "message": "internal detail"}, (403, None)),
        (500, {"code": "XX000", "message": "internal detail"}, (503, None)),
        (404, {"code": "PGRST202", "message": "internal detail"}, (503, None)),
        (502, ["unexpected"], (503, None)),
    ],
)
def test_only_our_own_messages_reach_the_user(client, supabase, status, body, expected):
    answers(supabase, "delete_group", status, body)
    response = client.delete(f"/groups/{GROUP}")
    assert response.status_code == expected[0]
    if expected[1]:
        assert response.json() == {"detail": expected[1]}
    assert "internal detail" not in response.text


@pytest.mark.parametrize("name", ["", "   ", "x" * 101, "two\nlines"])
def test_invalid_names_are_refused(client, supabase, name):
    assert client.post("/groups", json={"name": name}).status_code == 422
    assert sent(supabase) == []


def test_every_group_route_needs_a_token(client):
    del client.headers["Authorization"]
    paths = {
        (method.upper(), path)
        for path, methods in client.get("/openapi.json").json()["paths"].items()
        for method in methods
        if path.startswith("/groups")
    }
    assert len(paths) == 11
    for method, path in paths:
        for name in ("group_id", "membership_id", "invitation_id"):
            path = path.replace(f"{{{name}}}", GROUP)
        assert client.request(method, path, json={}).status_code == 401, (method, path)
