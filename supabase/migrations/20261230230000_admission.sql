-- Controlled registration (issue #12): invitation-only, at most 100 accounts.
--
--   1. The operator issues an invitation for one email address. Only a digest of its secret is
--      stored. See scripts/invitations.py.
--   2. The backend exchanges the secret's digest for a short-lived, single-use ticket. Only the
--      ticket's digest is stored.
--   3. Sign-up carries the ticket. A trigger on auth.users checks capacity and consumes the
--      invitation in the transaction that creates the account, whichever Auth endpoint is used.
--
-- The invitation secret itself never reaches Postgres or Supabase Auth.

create schema private;
revoke all on schema private from public;

comment on schema private is
    'Internal objects. Not exposed through the Data API. Do not add it to the exposed schemas.';

-- New functions are executable by everyone unless this is revoked before they are created.
alter default privileges for role postgres revoke execute on functions from public;

create table private.registration_capacity (
    singleton boolean primary key default true check (singleton),
    -- The upper bound is the product limit. Raising it takes a new migration.
    max_users integer not null default 100 check (max_users between 0 and 100)
);
insert into private.registration_capacity default values;

create table private.app_invitations (
    id uuid primary key default gen_random_uuid(),
    email text not null check (email = lower(btrim(email)) and email like '%_@_%'),
    secret_digest bytea not null unique check (octet_length(secret_digest) = 32),
    created_at timestamptz not null default now(),
    created_by text not null default session_user,
    expires_at timestamptz not null default now() + interval '7 days',
    revoked_at timestamptz,
    redeemed_at timestamptz,
    -- No foreign key: the invitation stays used after the account is deleted.
    redeemed_user_id uuid,
    -- At most one live ticket. Requesting another replaces it.
    ticket_digest bytea unique check (octet_length(ticket_digest) = 32),
    ticket_expires_at timestamptz,
    check ((ticket_digest is null) = (ticket_expires_at is null)),
    check ((redeemed_at is null) = (redeemed_user_id is null)),
    check (redeemed_at is null or (revoked_at is null and ticket_digest is null))
);
create index app_invitations_email_idx on private.app_invitations (email);

-- Defense in depth: no role that serves API requests has a grant, and there are no policies.
alter table private.registration_capacity enable row level security;
alter table private.app_invitations enable row level security;
revoke all on all tables in schema private from public, anon, authenticated, service_role;

-- Operator functions. Only the database owner can run them.

create function private.issue_app_invitation(p_email text, p_secret_digest bytea)
returns timestamptz
language sql
set search_path = ''
as $$
    -- One open invitation per address, so an old one cannot be used after an account is deleted.
    update private.app_invitations
    set revoked_at = now(), ticket_digest = null, ticket_expires_at = null
    where email = lower(btrim(p_email)) and redeemed_at is null and revoked_at is null;

    insert into private.app_invitations (email, secret_digest)
    values (lower(btrim(p_email)), p_secret_digest)
    returning expires_at;
$$;

create function private.revoke_app_invitation(p_email text)
returns integer
language sql
set search_path = ''
as $$
    with revoked as (
        update private.app_invitations
        set revoked_at = now(), ticket_digest = null, ticket_expires_at = null
        where email = lower(btrim(p_email)) and redeemed_at is null and revoked_at is null
        returning 1
    )
    select count(*)::integer from revoked;
$$;

-- Called by the backend through the Data API with the public key, so it needs no privileged
-- credential. It is safe to expose: without the 256-bit invitation secret it only ever answers
-- 'unavailable', and it does not say why.
create function public.issue_admission_ticket(
    p_email text, p_secret_digest text, p_ticket_digest text
)
returns text
language plpgsql
security definer
set search_path = ''
as $$
declare
    v_invitation_id uuid;
begin
    if p_secret_digest !~ '^[0-9a-f]{64}$' or p_ticket_digest !~ '^[0-9a-f]{64}$' then
        return 'unavailable';
    end if;

    select i.id into v_invitation_id
    from private.app_invitations i
    where i.secret_digest = decode(p_secret_digest, 'hex')
      and i.email = lower(btrim(p_email))
      and i.redeemed_at is null
      and i.revoked_at is null
      and i.expires_at > clock_timestamp()
    for update;

    if v_invitation_id is null then
        return 'unavailable';
    end if;

    -- An early answer for the backend's diagnostics. The trigger below enforces the limit.
    if (select count(*) from auth.users u where u.deleted_at is null)
       >= (select c.max_users from private.registration_capacity c) then
        return 'full';
    end if;

    update private.app_invitations
    set ticket_digest = decode(p_ticket_digest, 'hex'),
        ticket_expires_at = least(expires_at, clock_timestamp() + interval '5 minutes')
    where id = v_invitation_id;
    return 'issued';
end;
$$;
revoke all on function public.issue_admission_ticket(text, text, text)
    from public, anon, authenticated, service_role;
grant execute on function public.issue_admission_ticket(text, text, text) to anon;

-- The enforcement point. It runs for every way of creating an account, including admin calls.
-- It also removes the ticket from the new row, so it does not depend on another trigger's order.
create function private.admit_account()
returns trigger
language plpgsql
security definer
set search_path = ''
as $$
declare
    v_ticket text := new.raw_user_meta_data ->> 'admission_ticket';
    v_max_users integer;
    v_invitation_id uuid;
begin
    -- The count below must see every admission that committed before the lock was granted. Only
    -- this isolation level takes a new snapshot for each statement.
    if current_setting('transaction_isolation') <> 'read committed' then
        raise exception 'admission rejected: isolation level' using errcode = 'WB003';
    end if;

    -- One admission at a time, until this transaction commits or rolls back.
    select c.max_users into v_max_users from private.registration_capacity c for update;

    if v_max_users is null
       or (select count(*) from auth.users u where u.deleted_at is null) >= v_max_users then
        raise exception 'admission rejected: capacity' using errcode = 'WB001';
    end if;

    -- The ticket comes from the client, so it is only a lookup value. The email must match the
    -- invitation's own record.
    update private.app_invitations i
    set redeemed_at = clock_timestamp(),
        redeemed_user_id = new.id,
        ticket_digest = null,
        ticket_expires_at = null
    where i.ticket_digest = sha256(convert_to(v_ticket, 'UTF8'))
      and i.ticket_expires_at > clock_timestamp()
      and i.email = lower(new.email)
      and i.redeemed_at is null
      and i.revoked_at is null
      and i.expires_at > clock_timestamp()
    returning i.id into v_invitation_id;

    if v_invitation_id is null then
        raise exception 'admission rejected: ticket' using errcode = 'WB002';
    end if;

    new.raw_user_meta_data := new.raw_user_meta_data - 'admission_ticket';
    return new;
end;
$$;

create trigger workout_buddys_admit_account
    before insert on auth.users
    for each row execute function private.admit_account();

-- Housekeeping, not a security control: Auth copies sign-up metadata into the identity record and
-- writes it to the user again after the insert, so remove the spent ticket there too.
create function private.strip_user_ticket()
returns trigger
language plpgsql
set search_path = ''
as $$
begin
    new.raw_user_meta_data := new.raw_user_meta_data - 'admission_ticket';
    return new;
end;
$$;

create function private.strip_identity_ticket()
returns trigger
language plpgsql
set search_path = ''
as $$
begin
    new.identity_data := new.identity_data - 'admission_ticket';
    return new;
end;
$$;

create trigger workout_buddys_strip_ticket
    before update on auth.users
    for each row when (new.raw_user_meta_data ? 'admission_ticket')
    execute function private.strip_user_ticket();

create trigger workout_buddys_strip_ticket
    before insert or update on auth.identities
    for each row when (new.identity_data ? 'admission_ticket')
    execute function private.strip_identity_ticket();
