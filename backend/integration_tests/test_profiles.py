"""Private profiles through the real Data API, and the exact permissions behind them."""

import local_db
import pytest
from support import run_together

MIGRATIONS = sorted((local_db.ROOT / "supabase/migrations").glob("*.sql"))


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


def permissions(connection):
    """Everything the API roles may do with the objects these migrations create."""
    rows = connection.execute(
        """
        select r.rolname, 'private', 'usage' from pg_roles r
        where has_schema_privilege(r.oid, 'private', 'usage')
          and r.rolname in ('anon', 'authenticated', 'service_role', 'authenticator')
        union all
        select grantee, table_name, lower(privilege_type) from information_schema.table_privileges
        where grantee <> 'postgres'
          and (table_schema = 'private' or (table_schema, table_name) = ('public', 'profiles'))
        union all
        select grantee, table_name || '.' || column_name, lower(privilege_type)
        from information_schema.column_privileges
        where grantee <> 'postgres' and privilege_type <> 'SELECT'
          and (table_schema = 'private' or (table_schema, table_name) = ('public', 'profiles'))
        union all
        select coalesce(r.rolname, 'PUBLIC'), p.proname, 'execute'
        from pg_proc p
        cross join lateral aclexplode(coalesce(p.proacl, acldefault('f', p.proowner))) a
        left join pg_roles r on r.oid = a.grantee
        where (p.pronamespace = 'private'::regnamespace or p.proname = 'issue_admission_ticket')
          and r.rolname is distinct from 'postgres'
        """
    ).fetchall()
    return {" ".join(row) for row in rows}


EXPECTED = {
    "authenticated private usage",
    "authenticated is_verified_user execute",
    "anon issue_admission_ticket execute",
    "authenticated profiles select",
    "authenticated profiles.id insert",
    "authenticated profiles.display_name update",
    "authenticated profiles.timezone update",
    "authenticated profiles.weight_unit update",
    "authenticated profiles.distance_unit update",
}


def test_api_roles_have_exactly_the_intended_permissions(db):
    with db.new_connection() as connection:
        assert permissions(connection) == EXPECTED
        connection.rollback()


def test_the_migrations_are_also_safe_with_the_hosted_projects_defaults(db):
    """The hosted project grants new public objects to every API role and has a Users table."""
    roles = "anon, authenticated, service_role"
    with db.new_connection() as connection:
        connection.execute(
            "drop table public.profiles;"
            "drop schema private cascade;"
            "drop function public.issue_admission_ticket(text, text, text);"
            "alter default privileges for role postgres grant execute on functions to public;"
            f"alter default privileges in schema public grant all on tables to {roles};"
            f"alter default privileges in schema public grant all on functions to {roles};"
            'create table public."Users" (id bigint primary key, created_at timestamptz);'
            'insert into public."Users" values (1, now());'
        )
        before = connection.execute(
            "select relacl::text from pg_class where relname = 'Users'"
        ).fetchone()
        assert "anon=" in before[0], "the hosted defaults were not reproduced"
        for migration in MIGRATIONS:
            connection.execute(migration.read_text(encoding="utf-8"))
        assert permissions(connection) == EXPECTED
        after = connection.execute(
            "select relacl::text from pg_class where relname = 'Users'"
        ).fetchone()
        assert after == before
        assert connection.execute('select count(*) from public."Users"').fetchone() == (1,)
        connection.rollback()


def test_row_level_security_is_on_for_every_application_table(db):
    unprotected = db.execute(
        "select oid::regclass::text from pg_class where relkind = 'r' and not relrowsecurity"
        " and relnamespace in ('public'::regnamespace, 'private'::regnamespace)"
    ).fetchall()
    assert unprotected == []


def test_updated_at_is_kept_by_the_database(db, two_users):
    db.execute("update public.profiles set updated_at = '2000-01-01'")
    assert db.value("select updated_at > now() - interval '1 minute' from public.profiles")
