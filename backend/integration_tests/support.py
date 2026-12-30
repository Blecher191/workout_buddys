"""Helpers for the database integration tests. Synthetic identities and data only."""

import html
import json
import re
import secrets
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from threading import Barrier

import psycopg

FIXTURES = Path(__file__).parent / "fixtures"
EMAIL_DOMAIN = "example.test"


def new_email(label: str = "user") -> str:
    return f"{label}-{uuid.uuid4().hex}@{EMAIL_DOMAIN}"


def run_together(jobs):
    """Run callables at the same moment on separate threads and return their results in order."""
    barrier = Barrier(len(jobs))

    def released(job):
        barrier.wait(timeout=30)
        return job()

    with ThreadPoolExecutor(max_workers=len(jobs)) as pool:
        return [future.result() for future in [pool.submit(released, job) for job in jobs]]


class Database:
    """Privileged SQL access for test setup and checking results. Never proof of RLS."""

    def __init__(self, connection: psycopg.Connection, url: str):
        self._connection = connection
        self._url = url

    def execute(self, query, params=None):
        return self._connection.execute(query, params)

    def value(self, query, params=None):
        return self.execute(query, params).fetchone()[0]

    def new_connection(self) -> psycopg.Connection:
        return psycopg.connect(self._url)

    def delete_test_users(self):
        self.execute("delete from auth.users where email like %s", (f"%@{EMAIL_DOMAIN}",))

    def reload_api_schema(self):
        self.execute("notify pgrst, 'reload schema'")


@dataclass(frozen=True)
class Session:
    user_id: str
    email: str
    password: str = field(repr=False)
    access_token: str = field(repr=False)


class AuthClient:
    """The public Auth and Data APIs, used the way an application would use them."""

    def __init__(self, stack, http):
        self._stack = stack
        self._http = http
        self.sent_to_auth: list[str] = []

    def _auth(self, method, path, *, bearer=None, admin=False, body=None):
        key = self._stack.service_role_key if admin else self._stack.anon_key
        content = json.dumps(body or {})
        self.sent_to_auth.append(f"{path}\n{content}")
        return self._http.request(
            method,
            f"{self._stack.api_url}/auth/v1{path}",
            headers={
                "apikey": key,
                "Authorization": f"Bearer {bearer or key}",
                "Content-Type": "application/json",
            },
            content=content,
        )

    def signup(self, email, password=None, data=None):
        body = {"email": email, "password": password or secrets.token_urlsafe(16)}
        if data is not None:
            body["data"] = data
        return self._auth("POST", "/signup", body=body)

    def sign_in(self, email, password):
        return self._auth(
            "POST", "/token?grant_type=password", body={"email": email, "password": password}
        )

    def update_own_metadata(self, session, data):
        return self._auth("PUT", "/user", bearer=session.access_token, body={"data": data})

    def admin_create(self, email, metadata=None):
        body = {"email": email, "password": secrets.token_urlsafe(16), "email_confirm": True}
        return self._auth(
            "POST", "/admin/users", admin=True, body={**body, "user_metadata": metadata or {}}
        )

    def admin_invite(self, email, metadata=None):
        return self._auth(
            "POST", "/invite", admin=True, body={"email": email, "data": metadata or {}}
        )

    def admin_generate_link(self, email, metadata=None):
        body = {"type": "invite", "email": email, "data": metadata or {}}
        return self._auth("POST", "/admin/generate_link", admin=True, body=body)

    def confirm_email(self, email):
        """Follow the confirmation link from the locally captured message."""
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            found = self._http.get(
                f"{self._stack.mail_url}/api/v1/search", params={"query": f'to:"{email}"'}
            ).json()["messages"]
            if found:
                message = self._http.get(
                    f"{self._stack.mail_url}/api/v1/message/{found[0]['ID']}"
                ).json()
                link = re.search(r'href="([^"]*/auth/v1/verify[^"]*)"', message["HTML"])
                url = html.unescape(link.group(1))
                assert url.startswith(self._stack.api_url), "confirmation link is not local"
                response = self._http.get(url)
                assert response.status_code == 303
                assert "error" not in response.headers["location"]
                return
            time.sleep(0.1)
        raise AssertionError("no confirmation email was captured")

    def verified_user(self, label="user", data=None, email=None) -> Session:
        """Sign up, confirm by email and sign in: the same path a real user takes."""
        email = email or new_email(label)
        password = secrets.token_urlsafe(16)
        response = self.signup(email, password, data)
        assert response.status_code == 200, f"signup failed: {response.status_code}"
        self.confirm_email(email)
        response = self.sign_in(email, password)
        assert response.status_code == 200, f"sign-in failed: {response.status_code}"
        body = response.json()
        return Session(body["user"]["id"], email, password, body["access_token"])

    def rest(self, method, path, *, session=None, bearer=None, body=None, headers=None):
        """The Data API, as a signed-in user or, without a session, signed out."""
        token = session.access_token if session else (bearer or self._stack.anon_key)
        return self._http.request(
            method,
            f"{self._stack.api_url}/rest/v1/{path}",
            headers={
                "apikey": self._stack.anon_key,
                "Authorization": f"Bearer {token}",
                "Prefer": "return=representation",
                **(headers or {}),
            },
            json=body,
        )
