-- FEASIBILITY PROTOTYPE for issue #11. Not a migration and not a production design.
-- Applied and removed by the integration tests. Builder owns the real admission schema (S1-03).
--
-- Flow under test:
--   1. The backend receives the raw invitation secret and sends only its digest to Postgres.
--   2. The backend generates a random one-time ticket and stores only the ticket's digest.
--   3. Signup carries the ticket. The trigger on auth.users checks it and the invitation, and
--      consumes both in the transaction that creates the account.
create schema admission_prototype;
revoke all on schema admission_prototype from public;

create table admission_prototype.capacity (
    singleton boolean primary key default true check (singleton),
    max_users integer not null check (max_users >= 0)
);

create table admission_prototype.invitations (
    id uuid primary key default gen_random_uuid(),
    email text not null check (email = lower(email)),
    secret_digest bytea not null unique,
    expires_at timestamptz not null,
    revoked_at timestamptz,
    redeemed_at timestamptz,
    redeemed_user_id uuid
);

create table admission_prototype.tickets (
    ticket_digest bytea primary key,
    invitation_id uuid not null references admission_prototype.invitations (id) on delete cascade,
    expires_at timestamptz not null,
    consumed_at timestamptz
);

-- Returns true if a ticket was issued. The caller learns nothing about why it was not.
create function admission_prototype.issue_ticket(
    p_secret_digest bytea, p_email text, p_ticket_digest bytea, p_ttl interval
) returns boolean
language sql
set search_path = ''
as $$
    with issued as (
        insert into admission_prototype.tickets (ticket_digest, invitation_id, expires_at)
        select p_ticket_digest, i.id, least(i.expires_at, clock_timestamp() + p_ttl)
        from admission_prototype.invitations i
        where i.secret_digest = p_secret_digest
          and i.email = lower(p_email)
          and i.redeemed_at is null
          and i.revoked_at is null
          and i.expires_at > clock_timestamp()
        returning 1
    )
    select exists (select 1 from issued);
$$;

create function admission_prototype.admit() returns trigger
language plpgsql
security definer
set search_path = ''
as $$
declare
    v_ticket text := new.raw_user_meta_data ->> 'admission_ticket';
    v_digest bytea;
    v_invitation_id uuid;
begin
    -- One admission at a time, until this transaction commits or rolls back. Each statement below
    -- takes a new snapshot, so it sees every admission that committed before the lock was granted.
    perform pg_catalog.pg_advisory_xact_lock(pg_catalog.hashtext('admission_prototype'));

    if (select count(*) from auth.users where deleted_at is null)
       >= (select max_users from admission_prototype.capacity) then
        raise exception 'admission rejected: capacity' using errcode = 'WB001';
    end if;

    -- The ticket comes from the client, so it is only a lookup value. It must match a stored
    -- digest, and the email must match the invitation's own record.
    v_digest := pg_catalog.sha256(pg_catalog.convert_to(coalesce(v_ticket, ''), 'UTF8'));

    update admission_prototype.tickets t
    set consumed_at = clock_timestamp()
    from admission_prototype.invitations i
    where t.ticket_digest = v_digest
      and t.consumed_at is null
      and t.expires_at > clock_timestamp()
      and i.id = t.invitation_id
      and i.email = lower(new.email)
      and i.redeemed_at is null
      and i.revoked_at is null
      and i.expires_at > clock_timestamp()
    returning i.id into v_invitation_id;

    if v_invitation_id is null then
        raise exception 'admission rejected: ticket' using errcode = 'WB002';
    end if;

    update admission_prototype.invitations
    set redeemed_at = clock_timestamp(), redeemed_user_id = new.id
    where id = v_invitation_id;

    return new;
end;
$$;

create trigger admission_prototype_admit
    before insert on auth.users
    for each row execute function admission_prototype.admit();

-- Housekeeping, not a security control: drop the spent ticket from everything Auth stores. Auth
-- writes signup metadata again after the insert, so updates and identities need this too.
create function admission_prototype.strip_user_ticket() returns trigger
language plpgsql
set search_path = ''
as $$
begin
    new.raw_user_meta_data := new.raw_user_meta_data - 'admission_ticket';
    return new;
end;
$$;

create function admission_prototype.strip_identity_ticket() returns trigger
language plpgsql
set search_path = ''
as $$
begin
    new.identity_data := new.identity_data - 'admission_ticket';
    return new;
end;
$$;

-- Same-event triggers fire in name order, so "strip" runs after "admit" has read the ticket.
create trigger admission_prototype_strip
    before insert or update on auth.users
    for each row execute function admission_prototype.strip_user_ticket();

create trigger admission_prototype_strip
    before insert or update on auth.identities
    for each row execute function admission_prototype.strip_identity_ticket();

revoke all on all functions in schema admission_prototype from public;
-- Auth's own role runs the inserts and updates, so it needs to run these trigger functions.
grant usage on schema admission_prototype to supabase_auth_admin;
grant execute on function
    admission_prototype.strip_user_ticket(), admission_prototype.strip_identity_ticket()
    to supabase_auth_admin;
