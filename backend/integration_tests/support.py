"""Helpers for the database integration tests. Synthetic identities and data only."""

import hashlib
import html
import re
import secrets
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from threading import Barrier

import httpx2
import local_db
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
        synthetic = (f"%@{EMAIL_DOMAIN}",)
        # An account that owns a group cannot be deleted.
        self.execute(
            "delete from public.groups where owner_id in"
            " (select id from auth.users where email like %s)",
            synthetic,
        )
        # Auth replaces the address of an account that it only marks as deleted.
        self.execute(
            "delete from auth.users where email like %s or deleted_at is not null", synthetic
        )
        self.execute("delete from private.app_invitations where email like %s", synthetic)
        self.execute("update private.registration_capacity set max_users = 100")

    def reload_api_schema(self):
        self.execute("notify pgrst, 'reload schema'")


def digest(value: str) -> bytes:
    return hashlib.sha256(value.encode()).digest()


def with_ticket(ticket):
    return {"admission_ticket": ticket}


class Admission:
    """Invitations and tickets, issued through the same database functions the product uses."""

    def __init__(self, db: Database):
        self.db = db

    def set_free_places(self, places):
        self.db.execute(
            "update private.registration_capacity set max_users ="
            " (select count(*) from auth.users where deleted_at is null) + %s",
            (places,),
        )

    def invite(self, email) -> str:
        secret = local_db.CANARY_PREFIX + secrets.token_urlsafe(32)
        self.db.execute("select private.issue_app_invitation(%s, %s)", (email, digest(secret)))
        return secret

    def revoke(self, email) -> int:
        return self.db.value("select private.revoke_app_invitation(%s)", (email,))

    def expire(self, email):
        self.db.execute(
            "update private.app_invitations set expires_at = clock_timestamp() where email = %s",
            (email,),
        )

    def request_ticket(self, secret, email) -> tuple[str, str]:
        """The database's answer, and the ticket it is about."""
        ticket = secrets.token_urlsafe(32)
        answer = self.db.value(
            "select public.issue_admission_ticket(%s, %s, %s)",
            (email, digest(secret).hex(), digest(ticket).hex()),
        )
        return answer, ticket

    def ticket(self, secret, email) -> str:
        answer, ticket = self.request_ticket(secret, email)
        assert answer == "issued"
        return ticket

    def invited(self, label="invitee") -> tuple[str, str]:
        """An email address and a valid ticket for it."""
        email = new_email(label)
        return email, self.ticket(self.invite(email), email)

    def invited_at_capacity(self) -> tuple[str, str]:
        """A valid ticket although no place is free, as if the last one went a moment later."""
        limit = self.db.value("select max_users from private.registration_capacity")
        self.set_free_places(1)
        try:
            return self.invited("full")
        finally:
            self.db.execute("update private.registration_capacity set max_users = %s", (limit,))

    def accounts(self, *emails) -> int:
        return self.db.value(
            "select count(*) from auth.users where email = any(%s)", (list(emails),)
        )

    def is_unused(self, email) -> bool:
        return self.db.value(
            "select bool_and(redeemed_at is null) from private.app_invitations where email = %s",
            (email,),
        )


@dataclass(frozen=True)
class Session:
    user_id: str
    email: str
    password: str = field(repr=False)
    access_token: str = field(repr=False)


class AuthClient:
    """The public Auth and Data APIs, used the way an application would use them."""

    def __init__(self, stack, http, admission: Admission):
        self._stack = stack
        self._http = http
        self._admission = admission

    def _auth(self, method, path, *, bearer=None, admin=False, body=None):
        key = self._stack.service_role_key if admin else self._stack.anon_key
        return self._http.request(
            method,
            f"{self._stack.api_url}/auth/v1{path}",
            headers={
                "apikey": key,
                "Authorization": f"Bearer {bearer or key}",
            },
            json=body or {},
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

    def public(self, path, body):
        """Any Auth endpoint, called with only the public key."""
        return self._auth("POST", path, body=body)

    def update_user(self, session, body):
        return self._auth("PUT", "/user", bearer=session.access_token, body=body)

    def admin_create(self, email, metadata=None):
        body = {"email": email, "password": secrets.token_urlsafe(16), "email_confirm": True}
        return self._auth(
            "POST", "/admin/users", admin=True, body={**body, "user_metadata": metadata or {}}
        )

    def admin_delete(self, user_id, soft=False):
        body = {"should_soft_delete": soft}
        return self._auth("DELETE", f"/admin/users/{user_id}", admin=True, body=body)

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

    def verified_user(self, label="user") -> Session:
        """Sign up with a ticket, confirm by email and sign in."""
        email, ticket = self._admission.invited(label)
        password = secrets.token_urlsafe(16)
        response = self.signup(email, password, with_ticket(ticket))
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


class Recorder(httpx2.AsyncBaseTransport):
    """A real network connection that also keeps everything the backend sends to Supabase."""

    def __init__(self):
        self._real = httpx2.AsyncHTTPTransport()
        self.sent: list[str] = []

    async def handle_async_request(self, request):
        body = (await request.aread()).decode()
        self.sent.append(f"{request.method} {request.url}\n{request.headers.raw}\n{body}")
        return await self._real.handle_async_request(request)

    async def aclose(self):
        await self._real.aclose()


class Backend:
    """The FastAPI application, used the way a browser would use it."""

    def __init__(self, app, client, recorder):
        self._app = app
        self.client = client
        self.sent = recorder.sent

    def lift_limits(self):
        """For tests that make more requests than one person may."""
        from app.limits import Throttle

        for name in ("email_by_client", "email_by_address", "login_by_client", "login_by_address"):
            setattr(self._app.state.accounts, name, Throttle(10_000, 3600))

    def skip_login_wait(self):
        self._app.state.accounts.login_min_seconds = 0

    def reset_limits(self):
        accounts = self._app.state.accounts
        fresh = type(accounts)(accounts.supabase, accounts.login_min_seconds, accounts.jobs)
        self._app.state.accounts = fresh

    def finish_jobs(self):
        self.client.portal.call(self._app.state.accounts.jobs.drain)

    def register(self, email, password, invitation):
        response = self.client.post(
            "/auth/register",
            json={"email": email, "password": password, "invitation": invitation},
        )
        self.finish_jobs()
        return response

    def resend(self, email):
        response = self.client.post("/auth/resend-confirmation", json={"email": email})
        self.finish_jobs()
        return response

    def login(self, email, password):
        return self.client.post("/auth/login", json={"email": email, "password": password})

    def profile(self, token, **changes):
        headers = {"Authorization": f"Bearer {token}"}
        if changes:
            return self.client.patch("/profile", headers=headers, json=changes)
        return self.client.get("/profile", headers=headers)
