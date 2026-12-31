-- Private profiles (issue #12): one per account, visible only to its verified owner.

-- For row-level security policies. Reads the current account rather than token claims, so access
-- ends at once if the account is deleted, banned or no longer verified.
create function private.is_verified_user()
returns boolean
language sql
stable
security definer
set search_path = ''
as $$
    select exists (
        select 1
        from auth.users u
        where u.id = (select auth.uid())
          and u.email_confirmed_at is not null
          and u.deleted_at is null
          and (u.banned_until is null or u.banned_until <= now())
    );
$$;
revoke all on function private.is_verified_user()
    from public, anon, authenticated, service_role;
grant usage on schema private to authenticated;
grant execute on function private.is_verified_user() to authenticated;

create table public.profiles (
    id uuid primary key references auth.users (id) on delete cascade,
    -- Null until the user chooses one.
    display_name text check (
        char_length(display_name) between 1 and 50
        and display_name !~ '^\s|\s$|[[:cntrl:]]'
    ),
    timezone text not null default 'UTC',
    weight_unit text not null default 'kg' check (weight_unit in ('kg', 'lb')),
    distance_unit text not null default 'km' check (distance_unit in ('km', 'mi')),
    created_at timestamptz not null default now(),
    updated_at timestamptz not null default now()
);

create function private.check_profile()
returns trigger
language plpgsql
set search_path = ''
as $$
begin
    if (tg_op = 'INSERT' or new.timezone is distinct from old.timezone)
       and not exists (
           select 1 from pg_catalog.pg_timezone_names t
           where t.name = new.timezone and t.name ~ '^(UTC$|[A-Z][A-Za-z_]+/)'
       ) then
        raise exception 'unknown timezone' using errcode = 'check_violation';
    end if;
    new.updated_at := now();
    return new;
end;
$$;

create trigger check_profile
    before insert or update on public.profiles
    for each row execute function private.check_profile();

-- The hosted project grants new public tables to the API roles by default, so start from nothing.
revoke all on public.profiles from public, anon, authenticated, service_role;
grant select on public.profiles to authenticated;
-- Everything but the id is filled in by the database.
grant insert (id) on public.profiles to authenticated;
grant update (display_name, timezone, weight_unit, distance_unit)
    on public.profiles to authenticated;

alter table public.profiles enable row level security;

create policy profiles_select_own on public.profiles
    for select to authenticated
    using (id = (select auth.uid()) and (select private.is_verified_user()));

create policy profiles_insert_own on public.profiles
    for insert to authenticated
    with check (id = (select auth.uid()) and (select private.is_verified_user()));

create policy profiles_update_own on public.profiles
    for update to authenticated
    using (id = (select auth.uid()) and (select private.is_verified_user()))
    with check (id = (select auth.uid()) and (select private.is_verified_user()));
