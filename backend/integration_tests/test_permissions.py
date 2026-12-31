"""The exact permissions of the API roles, and what the migrations do to an existing database."""

import local_db

MIGRATIONS = sorted((local_db.ROOT / "supabase/migrations").glob("*.sql"))
WORKOUTS = next(path for path in MIGRATIONS if path.name.endswith("_workouts.sql"))


def permissions(connection):
    """Everything the API roles may do with application objects."""
    rows = connection.execute(
        """
        select r.rolname, 'private', 'usage' from pg_roles r
        where has_schema_privilege(r.oid, 'private', 'usage')
          and r.rolname in ('anon', 'authenticated', 'service_role', 'authenticator')
        union all
        select grantee, table_name, lower(privilege_type) from information_schema.table_privileges
        where grantee <> 'postgres'
          and table_schema in ('private', 'public') and table_name <> 'Users'
        union all
        select grantee, table_name || '.' || column_name, lower(privilege_type)
        from information_schema.column_privileges
        where grantee <> 'postgres' and privilege_type <> 'SELECT'
          and table_schema in ('private', 'public') and table_name <> 'Users'
        union all
        select coalesce(r.rolname, 'PUBLIC'), p.proname, 'execute'
        from pg_proc p
        cross join lateral aclexplode(coalesce(p.proacl, acldefault('f', p.proowner))) a
        left join pg_roles r on r.oid = a.grantee
        where p.pronamespace in ('private'::regnamespace, 'public'::regnamespace)
          and p.proowner = 'postgres'::regrole and r.rolname is distinct from 'postgres'
        """
    ).fetchall()
    return {" ".join(row) for row in rows}


# For each table: what clients may insert, what they may update, and whether they may delete.
TABLES = {
    "profiles": ("id", "display_name timezone weight_unit distance_unit", False),
    "muscle_groups": ("", "", False),
    "exercises": ("name exercise_type", "name archived", False),
    "exercise_muscle_groups": ("exercise_id muscle_group involvement", "involvement", True),
    "workout_plans": ("name split_type is_active", "name split_type is_active next_day_id", True),
    "workout_plan_days": ("plan_id name position", "name position", True),
    "workout_plan_exercises": (
        "plan_day_id exercise_id position target_sets target_reps",
        "exercise_id position target_sets target_reps",
        True,
    ),
    "workout_sessions": (
        "plan_day_id occurred_on timezone started_at duration_seconds status notes",
        "occurred_on timezone started_at duration_seconds status notes",
        True,
    ),
    "workout_entries": (
        "session_id exercise_id position performance_state duration_seconds distance_meters",
        "position performance_state duration_seconds distance_meters",
        True,
    ),
    "workout_entry_muscles": ("", "", False),
    "strength_sets": ("entry_id set_number reps weight_kg", "set_number reps weight_kg", True),
}
EXPECTED = {
    "authenticated private usage",
    "authenticated is_verified_user execute",
    "anon issue_admission_ticket execute",
}
for table, (inserted, updated, deletes) in TABLES.items():
    EXPECTED.add(f"authenticated {table} select")
    EXPECTED.update(f"authenticated {table}.{column} insert" for column in inserted.split())
    EXPECTED.update(f"authenticated {table}.{column} update" for column in updated.split())
    if deletes:
        EXPECTED.add(f"authenticated {table} delete")


def remove_application(connection):
    """Undo every migration, inside a transaction that the test rolls back."""
    tables = ", ".join(f"public.{table}" for table in TABLES)
    connection.execute(
        f"drop table {tables} cascade; drop schema private cascade;"
        "drop function public.issue_admission_ticket(text, text, text);"
        "alter default privileges for role postgres grant execute on functions to public;"
    )


def apply(connection, *migrations):
    for migration in migrations:
        connection.execute(migration.read_text(encoding="utf-8"))


def test_api_roles_have_exactly_the_intended_permissions(db):
    with db.new_connection() as connection:
        assert permissions(connection) == EXPECTED
        connection.rollback()


def test_the_migrations_are_also_safe_with_the_hosted_projects_defaults(db):
    """The hosted project grants new public objects to every API role and has a Users table."""
    roles = "anon, authenticated, service_role"
    acl = "select relacl::text from pg_class where relname = 'Users'"
    with db.new_connection() as connection:
        remove_application(connection)
        connection.execute(
            f"alter default privileges in schema public grant all on tables to {roles};"
            f"alter default privileges in schema public grant all on functions to {roles};"
            'create table public."Users" (id bigint primary key, created_at timestamptz);'
            'insert into public."Users" values (1, now());'
        )
        before = connection.execute(acl).fetchone()
        assert "anon=" in before[0], "the hosted defaults were not reproduced"
        apply(connection, *MIGRATIONS)
        assert permissions(connection) == EXPECTED
        assert connection.execute(acl).fetchone() == before
        assert connection.execute('select count(*) from public."Users"').fetchone() == (1,)
        connection.rollback()


def test_the_workout_migration_keeps_existing_accounts_and_profiles(db, auth):
    """Forward migration: apply it to a database that already has the earlier schema and data."""
    user = auth.verified_user()
    with db.new_connection() as connection:
        remove_application(connection)
        apply(connection, *MIGRATIONS[: MIGRATIONS.index(WORKOUTS)])
        connection.execute(
            "insert into public.profiles (id, display_name, timezone, weight_unit)"
            " values (%s, 'Ada', 'Europe/Madrid', 'lb')",
            (user.user_id,),
        )
        records = "select u.id, u.email, p.* from auth.users u join public.profiles p using (id)"
        before = connection.execute(records).fetchall()
        assert len(before) == 1
        apply(connection, WORKOUTS)
        assert connection.execute(records).fetchall() == before
        # The existing account can use the new tables at once.
        claim = "select set_config('request.jwt.claim.sub', %s, true)"
        connection.execute(claim, (user.user_id,))
        connection.execute("set local role authenticated")
        connection.execute(
            "insert into public.workout_plans (name, split_type) values ('Mine', 'freestyle')"
        )
        owner = connection.execute("select user_id::text from public.workout_plans").fetchone()
        assert owner == (user.user_id,)
        connection.rollback()


def test_row_level_security_is_on_for_every_application_table(db):
    unprotected = db.execute(
        "select oid::regclass::text from pg_class where relkind = 'r' and not relrowsecurity"
        " and relnamespace in ('public'::regnamespace, 'private'::regnamespace)"
    ).fetchall()
    assert unprotected == []
