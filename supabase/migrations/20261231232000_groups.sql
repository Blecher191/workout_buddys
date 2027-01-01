-- Private groups, memberships and invitations (issue #14). See docs/groups.md.
--
-- Clients have no access to these tables. They call the functions at the end of this file, which
-- check the caller and do each operation in one transaction. Every change to a group first locks
-- its row, so changes to one group happen one at a time: joining, leaving, removal, revocation,
-- transfer and deletion cannot overlap.

create table public.groups (
    id uuid primary key default gen_random_uuid(),
    name text not null check (
        char_length(name) between 1 and 100 and name !~ '^\s|\s$|[[:cntrl:]]'
    ),
    -- Refuses to delete an account that owns a group, whoever asks. First resolve each group.
    owner_id uuid not null references auth.users (id) on delete restrict,
    created_at timestamptz not null default now(),
    updated_at timestamptz not null default now()
);

create table public.group_memberships (
    -- A new id each time someone joins, so that nothing tied to an earlier membership returns.
    id uuid primary key default gen_random_uuid(),
    group_id uuid not null references public.groups (id) on delete cascade,
    user_id uuid not null references auth.users (id) on delete cascade,
    joined_at timestamptz not null default now(),
    unique (group_id, user_id)
);
create index group_memberships_user_idx on public.group_memberships (user_id);

-- The owner is always a member. Deferred, because a new group is created before its first
-- membership, and so that deleting a group can delete its owner's membership too.
alter table public.groups
    add foreign key (id, owner_id) references public.group_memberships (group_id, user_id)
        deferrable initially deferred;
create index groups_owner_idx on public.groups (owner_id);

create trigger touch_updated_at before update on public.groups
    for each row execute function private.touch_updated_at();

create table private.group_invitations (
    id uuid primary key default gen_random_uuid(),
    group_id uuid not null references public.groups (id) on delete cascade,
    -- One invitation, two ways to use it. Only digests are stored.
    code_digest bytea not null unique check (octet_length(code_digest) = 32),
    link_digest bytea not null unique check (octet_length(link_digest) = 32),
    max_uses integer not null default 10 check (max_uses between 1 and 100),
    -- Counted here rather than from the redemptions, which disappear with their accounts.
    use_count integer not null default 0 check (use_count between 0 and max_uses),
    created_at timestamptz not null,
    expires_at timestamptz not null,
    revoked_at timestamptz
);
create index group_invitations_group_idx on private.group_invitations (group_id);

create table private.group_invitation_redemptions (
    invitation_id uuid not null references private.group_invitations (id) on delete cascade,
    user_id uuid not null references auth.users (id) on delete cascade,
    redeemed_at timestamptz not null default now(),
    primary key (invitation_id, user_id)
);
create index group_invitation_redemptions_user_idx
    on private.group_invitation_redemptions (user_id);

-- The last time the owner removed someone. Leaving voluntarily is not recorded here.
create table private.group_removals (
    group_id uuid not null references public.groups (id) on delete cascade,
    user_id uuid not null references auth.users (id) on delete cascade,
    removed_at timestamptz not null,
    primary key (group_id, user_id)
);
create index group_removals_user_idx on private.group_removals (user_id);

create table private.group_join_attempts (
    user_id uuid primary key references auth.users (id) on delete cascade,
    window_start timestamptz not null,
    attempts integer not null,
    last_digest text,
    last_result jsonb
);

-- No policies: these tables are only for the functions below. The hosted project grants new public
-- tables to the API roles by default, so revoke that.
alter table public.groups enable row level security;
alter table public.group_memberships enable row level security;
alter table private.group_invitations enable row level security;
alter table private.group_invitation_redemptions enable row level security;
alter table private.group_removals enable row level security;
alter table private.group_join_attempts enable row level security;
revoke all on
    public.groups, public.group_memberships,
    private.group_invitations, private.group_invitation_redemptions, private.group_removals,
    private.group_join_attempts
    from public, anon, authenticated, service_role;

-- Helpers

-- Locks protect these rules only if the statement after a lock sees what was committed before it.
-- Only this isolation level takes a new snapshot for each statement. The Data API and Auth use it.
create function private.require_read_committed()
returns void
language plpgsql
set search_path = ''
as $$
begin
    if current_setting('transaction_isolation') <> 'read committed' then
        raise exception 'unsupported isolation level' using errcode = 'WB003';
    end if;
end;
$$;

create function private.require_verified_user()
returns uuid
language plpgsql
set search_path = ''
as $$
begin
    perform private.require_read_committed();
    if not private.is_verified_user() then
        raise exception 'not a verified user' using errcode = 'insufficient_privilege';
    end if;
    return auth.uid();
end;
$$;

-- Locks an account until the end of the transaction, and says whether it still exists. This makes
-- the change wait for a deletion that is in progress, and a deletion wait for the change. Accounts
-- are locked after groups, except by someone acting on their own account.
create function private.lock_account(p_user_id uuid)
returns boolean
language plpgsql
set search_path = ''
as $$
begin
    perform 1 from auth.users u where u.id = p_user_id and u.deleted_at is null for share;
    return found;
end;
$$;

-- For callers who are about to become a member. Their own account is locked before any group.
create function private.lock_caller()
returns uuid
language plpgsql
set search_path = ''
as $$
declare
    v_user_id uuid := private.require_verified_user();
begin
    if not private.lock_account(v_user_id) then
        raise exception 'not a verified user' using errcode = 'insufficient_privilege';
    end if;
    return v_user_id;
end;
$$;

-- Auth can also mark an account as deleted and keep its row, which no foreign key notices. Apply
-- the same rules: refuse it for an owner, and end every other membership. The account is already
-- locked here, so nobody can add it to a group or make it an owner until this has finished.
create function private.end_memberships()
returns trigger
language plpgsql
security definer
set search_path = ''
as $$
begin
    perform private.require_read_committed();
    if exists (select 1 from public.groups g where g.owner_id = new.id) then
        raise exception 'account owns a group' using errcode = 'restrict_violation';
    end if;
    delete from public.group_memberships m where m.user_id = new.id;
    return new;
end;
$$;

create trigger workout_buddys_end_memberships
    before update on auth.users
    for each row when (old.deleted_at is null and new.deleted_at is not null)
    execute function private.end_memberships();

-- Locks a group for the rest of the transaction and checks the caller's role in it. The Data API
-- turns error PT404 into status 404, and so on. A group that the caller is not in looks the same as
-- one that does not exist.
create function private.lock_group(p_group_id uuid, p_owner_only boolean)
returns uuid
language plpgsql
set search_path = ''
as $$
declare
    v_user_id uuid := private.require_verified_user();
    v_owner_id uuid;
begin
    select g.owner_id into v_owner_id from public.groups g where g.id = p_group_id for update;
    -- A separate statement, so that it sees what changed while this one waited for the lock.
    if not exists (
        select 1 from public.group_memberships m
        where m.group_id = p_group_id and m.user_id = v_user_id
    ) then
        raise exception 'No such group.' using errcode = 'PT404';
    end if;
    if p_owner_only and v_owner_id <> v_user_id then
        raise exception 'Only the group owner can do this.' using errcode = 'PT403';
    end if;
    return v_owner_id;
end;
$$;

-- API functions

-- The caller may choose the id, so that repeating a request does not create a second group.
create function public.create_group(p_name text, p_group_id uuid default gen_random_uuid())
returns jsonb
language plpgsql
security definer
set search_path = ''
as $$
declare
    v_user_id uuid := private.lock_caller();
    v_group public.groups;
begin
    insert into public.groups (id, name, owner_id)
    values (p_group_id, p_name, v_user_id)
    on conflict (id) do nothing;
    if found then
        insert into public.group_memberships (group_id, user_id) values (p_group_id, v_user_id);
    end if;

    select * into v_group from public.groups g where g.id = p_group_id;
    if v_group.owner_id is distinct from v_user_id then
        raise exception 'Choose another group id.' using errcode = 'PT409';
    end if;
    return jsonb_build_object('id', v_group.id, 'name', v_group.name, 'is_owner', true);
end;
$$;

create function public.list_groups()
returns jsonb
language plpgsql
stable
security definer
set search_path = ''
as $$
declare
    v_user_id uuid := private.require_verified_user();
begin
    return (
        select coalesce(jsonb_agg(
            jsonb_build_object(
                'id', g.id, 'name', g.name, 'is_owner', g.owner_id = v_user_id
            ) order by g.name, g.id
        ), '[]')
        from public.group_memberships m
        join public.groups g on g.id = m.group_id
        where m.user_id = v_user_id
    );
end;
$$;

-- Members see each other's display name and nothing else from the profile. They are identified by
-- membership, not by account.
create function public.list_group_members(p_group_id uuid)
returns jsonb
language plpgsql
stable
security definer
set search_path = ''
as $$
declare
    v_user_id uuid := private.require_verified_user();
begin
    if not exists (
        select 1 from public.group_memberships m
        where m.group_id = p_group_id and m.user_id = v_user_id
    ) then
        raise exception 'No such group.' using errcode = 'PT404';
    end if;
    return (
        select jsonb_agg(
            jsonb_build_object(
                'membership_id', m.id,
                'display_name', p.display_name,
                'is_owner', m.user_id = g.owner_id,
                'is_me', m.user_id = v_user_id,
                'joined_at', m.joined_at
            ) order by m.joined_at, m.id
        )
        from public.group_memberships m
        join public.groups g on g.id = m.group_id
        left join public.profiles p on p.id = m.user_id
        where m.group_id = p_group_id
    );
end;
$$;

create function public.delete_group(p_group_id uuid)
returns void
language plpgsql
security definer
set search_path = ''
as $$
begin
    perform private.lock_group(p_group_id, true);
    delete from public.groups g where g.id = p_group_id;
end;
$$;

-- Leaving a group that the caller is not in does nothing, whether or not it exists.
create function public.leave_group(p_group_id uuid)
returns void
language plpgsql
security definer
set search_path = ''
as $$
declare
    v_user_id uuid := private.require_verified_user();
    v_owner_id uuid;
begin
    select g.owner_id into v_owner_id from public.groups g where g.id = p_group_id for update;
    if v_owner_id = v_user_id then
        raise exception 'Transfer or delete the group before leaving it.' using errcode = 'PT409';
    end if;
    delete from public.group_memberships m
    where m.group_id = p_group_id and m.user_id = v_user_id;
end;
$$;

create function public.remove_group_member(p_group_id uuid, p_membership_id uuid)
returns void
language plpgsql
security definer
set search_path = ''
as $$
declare
    v_owner_id uuid := private.lock_group(p_group_id, true);
    v_removed_id uuid;
begin
    -- Lock the account before its membership, in the order that deleting an account does.
    perform private.lock_account(m.user_id) from public.group_memberships m
    where m.id = p_membership_id and m.group_id = p_group_id;
    delete from public.group_memberships m
    where m.id = p_membership_id and m.group_id = p_group_id and m.user_id <> v_owner_id
    returning m.user_id into v_removed_id;

    if v_removed_id is not null then
        insert into private.group_removals (group_id, user_id, removed_at)
        values (p_group_id, v_removed_id, clock_timestamp())
        on conflict (group_id, user_id) do update set removed_at = excluded.removed_at;
    elsif exists (
        select 1 from public.group_memberships m
        where m.id = p_membership_id and m.group_id = p_group_id
    ) then
        raise exception 'Transfer or delete the group before leaving it.' using errcode = 'PT409';
    end if;
    -- Otherwise the member is already gone. Repeating a removal must not move its time, or it would
    -- cancel an invitation issued since.
end;
$$;

create function public.transfer_group(p_group_id uuid, p_membership_id uuid)
returns void
language plpgsql
security definer
set search_path = ''
as $$
declare
    v_owner_id uuid := private.lock_group(p_group_id, false);
    v_new_owner_id uuid;
begin
    select m.user_id into v_new_owner_id
    from public.group_memberships m
    where m.id = p_membership_id and m.group_id = p_group_id;

    if v_owner_id <> auth.uid() then
        -- Repeating a completed transfer succeeds. Members can already see who the owner is.
        if v_new_owner_id = v_owner_id then
            return;
        end if;
        raise exception 'Only the group owner can do this.' using errcode = 'PT403';
    end if;
    -- The member's account may have been deleted a moment ago, or marked as deleted.
    if v_new_owner_id is null or not private.lock_account(v_new_owner_id) then
        raise exception 'No such member.' using errcode = 'PT404';
    end if;
    update public.groups g set owner_id = v_new_owner_id where g.id = p_group_id;
end;
$$;

-- Returns the code and the link secret, which cannot be read again. They are generated here so that
-- nobody can choose a weak one, or test guesses by looking for duplicates.
create function public.create_group_invitation(p_group_id uuid, p_max_uses integer default 10)
returns jsonb
language plpgsql
security definer
set search_path = ''
as $$
declare
    -- 32 characters, without I, L, O and U. Each stands for 5 random bits.
    c_alphabet constant text := '0123456789ABCDEFGHJKMNPQRSTVWXYZ';
    v_random bytea := extensions.gen_random_bytes(12);
    v_code text := '';
    v_link_secret text := translate(
        encode(extensions.gen_random_bytes(32), 'base64'), '+/=', '-_'
    );
    v_invitation private.group_invitations;
begin
    perform private.lock_group(p_group_id, true);
    for i in 0..11 loop
        v_code := v_code || substr(c_alphabet, (get_byte(v_random, i) & 31) + 1, 1);
    end loop;

    -- The time is read under the lock, so it can be compared with removals.
    insert into private.group_invitations
        (group_id, code_digest, link_digest, max_uses, created_at, expires_at)
    select p_group_id, sha256(convert_to(v_code, 'UTF8')),
        sha256(convert_to(v_link_secret, 'UTF8')), p_max_uses, t.now, t.now + interval '7 days'
    from (select clock_timestamp() as now) t
    returning * into v_invitation;

    return jsonb_build_object(
        'id', v_invitation.id,
        'code', v_code,
        'link_secret', v_link_secret,
        'max_uses', v_invitation.max_uses,
        'expires_at', v_invitation.expires_at
    );
end;
$$;

create function public.list_group_invitations(p_group_id uuid)
returns jsonb
language plpgsql
security definer
set search_path = ''
as $$
begin
    perform private.lock_group(p_group_id, true);
    return (
        select coalesce(jsonb_agg(
            jsonb_build_object(
                'id', i.id,
                'use_count', i.use_count,
                'max_uses', i.max_uses,
                'created_at', i.created_at,
                'expires_at', i.expires_at,
                'revoked_at', i.revoked_at
            ) order by i.created_at desc, i.id
        ), '[]')
        from private.group_invitations i
        where i.group_id = p_group_id
    );
end;
$$;

-- Stops both the code and the link. People who already joined stay.
create function public.revoke_group_invitation(p_group_id uuid, p_invitation_id uuid)
returns void
language plpgsql
security definer
set search_path = ''
as $$
begin
    perform private.lock_group(p_group_id, true);
    update private.group_invitations i
    set revoked_at = coalesce(i.revoked_at, clock_timestamp())
    where i.id = p_invitation_id and i.group_id = p_group_id;
    if not found then
        raise exception 'No such invitation.' using errcode = 'PT404';
    end if;
end;
$$;

-- Joins the group of an invitation, given the digest of its code or its link secret. The caller has
-- already been counted against the limit.
create function private.redeem_invitation(p_user_id uuid, p_digest bytea)
returns jsonb
language plpgsql
set search_path = ''
as $$
declare
    v_invitation private.group_invitations;
    v_redeemed_before boolean;
begin
    select i.* into v_invitation
    from private.group_invitations i
    where i.code_digest = p_digest or i.link_digest = p_digest;

    -- Lock the group, then read the invitation again: it may have changed while waiting.
    perform 1 from public.groups g where g.id = v_invitation.group_id for update;
    select i.* into v_invitation
    from private.group_invitations i where i.id = v_invitation.id;
    if v_invitation.id is null then
        return jsonb_build_object('status', 'unavailable');
    end if;

    -- Someone who is already in the group has nothing to redeem. This also covers a repeated
    -- request whose first answer was lost.
    if exists (
        select 1 from public.group_memberships m
        where m.group_id = v_invitation.group_id and m.user_id = p_user_id
    ) then
        return jsonb_build_object('status', 'joined', 'group_id', v_invitation.group_id);
    end if;

    -- Someone who left may use the same invitation again without spending another use.
    v_redeemed_before := exists (
        select 1 from private.group_invitation_redemptions r
        where r.invitation_id = v_invitation.id and r.user_id = p_user_id
    );
    if v_invitation.revoked_at is not null
       or v_invitation.expires_at <= clock_timestamp()
       or (v_invitation.use_count >= v_invitation.max_uses and not v_redeemed_before)
       -- After a removal, only an invitation issued later counts.
       or exists (
           select 1 from private.group_removals x
           where x.group_id = v_invitation.group_id and x.user_id = p_user_id
             and x.removed_at >= v_invitation.created_at
       ) then
        return jsonb_build_object('status', 'unavailable');
    end if;

    if not v_redeemed_before then
        insert into private.group_invitation_redemptions (invitation_id, user_id)
        values (v_invitation.id, p_user_id);
        update private.group_invitations i
        set use_count = i.use_count + 1 where i.id = v_invitation.id;
    end if;
    insert into public.group_memberships (group_id, user_id)
    values (v_invitation.group_id, p_user_id);
    return jsonb_build_object('status', 'joined', 'group_id', v_invitation.group_id);
end;
$$;

-- Takes the SHA-256 digest of a code or a link secret. It deliberately returns nothing: read the
-- outcome with join_group_result(). A direct caller can make the Data API fail after a function
-- has run, for example by casting its result to a number. That undoes the count of attempts, while
-- the error message still shows the result. An outcome that can only be read once it has been
-- committed cannot be learned without being counted.
create function public.join_group(p_secret_digest text)
returns void
language plpgsql
security definer
set search_path = ''
as $$
declare
    c_attempts constant integer := 10;
    c_window constant interval := '15 minutes';
    v_user_id uuid := private.lock_caller();
    v_now timestamptz := clock_timestamp();
    v_attempt private.group_join_attempts;
    v_result jsonb;
begin
    -- Count every attempt before looking anything up, so that the limit says nothing about the
    -- invitation.
    insert into private.group_join_attempts as a (user_id, window_start, attempts)
    values (v_user_id, v_now, 1)
    on conflict (user_id) do update set
        window_start = case
            when a.window_start <= v_now - c_window then v_now else a.window_start
        end,
        attempts = case
            when a.window_start <= v_now - c_window then 1
            else least(a.attempts, c_attempts) + 1
        end
    returning * into v_attempt;

    if v_attempt.attempts > c_attempts then
        v_result := jsonb_build_object(
            'status', 'throttled',
            'retry_after', greatest(
                1, ceil(extract(epoch from v_attempt.window_start + c_window - v_now))
            )
        );
    elsif p_secret_digest ~ '^[0-9a-f]{64}$' then
        v_result := private.redeem_invitation(v_user_id, decode(p_secret_digest, 'hex'));
    else
        v_result := jsonb_build_object('status', 'unavailable');
    end if;
    update private.group_join_attempts a
    set last_digest = left(p_secret_digest, 64), last_result = v_result
    where a.user_id = v_user_id;
end;
$$;

-- The outcome of the caller's latest join_group(), or null if that was for another invitation.
create function public.join_group_result(p_secret_digest text)
returns jsonb
language plpgsql
stable
security definer
set search_path = ''
as $$
declare
    v_user_id uuid := private.require_verified_user();
begin
    return (
        select a.last_result from private.group_join_attempts a
        where a.user_id = v_user_id and a.last_digest = p_secret_digest
    );
end;
$$;

revoke all on function
    public.create_group(text, uuid), public.list_groups(), public.list_group_members(uuid),
    public.delete_group(uuid), public.leave_group(uuid),
    public.remove_group_member(uuid, uuid), public.transfer_group(uuid, uuid),
    public.create_group_invitation(uuid, integer), public.list_group_invitations(uuid),
    public.revoke_group_invitation(uuid, uuid), public.join_group(text),
    public.join_group_result(text)
    from public, anon, authenticated, service_role;
grant execute on function
    public.create_group(text, uuid), public.list_groups(), public.list_group_members(uuid),
    public.delete_group(uuid), public.leave_group(uuid),
    public.remove_group_member(uuid, uuid), public.transfer_group(uuid, uuid),
    public.create_group_invitation(uuid, integer), public.list_group_invitations(uuid),
    public.revoke_group_invitation(uuid, uuid), public.join_group(text),
    public.join_group_result(text)
    to authenticated;
