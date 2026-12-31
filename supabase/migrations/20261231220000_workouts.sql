-- Private plans and workouts (issue #13). See docs/workouts.md.
--
-- Two rules hold throughout:
--   * Every owned row has a user_id, and children reference their parent by (id, user_id). A row
--     can therefore never hang under another person's record, whichever role writes it. Clients
--     cannot write user_id: it defaults to the caller.
--   * A logged workout keeps its own copy of names, types and muscles, taken by the database.
--     Changing or deleting a plan or exercise does not alter it.

-- Reference data, maintained in migrations.

create table public.muscle_groups (
    key text primary key check (key ~ '^[a-z_]+$'),
    name text not null
);

create table public.exercises (
    id uuid primary key default gen_random_uuid(),
    -- Null for the shared catalog. A person's own exercises have their id.
    owner_id uuid default auth.uid() references auth.users (id) on delete cascade,
    name text not null check (
        char_length(name) between 1 and 100 and name !~ '^\s|\s$|[[:cntrl:]]'
    ),
    -- Not changeable by clients: plans and workouts depend on it.
    exercise_type text not null check (exercise_type in ('strength', 'cardio')),
    -- Clients archive exercises instead of deleting them.
    archived boolean not null default false,
    created_at timestamptz not null default now()
);
create index exercises_owner_idx on public.exercises (owner_id);

create table public.exercise_muscle_groups (
    exercise_id uuid not null references public.exercises (id) on delete cascade,
    muscle_group text not null references public.muscle_groups (key),
    involvement text not null check (involvement in ('primary', 'secondary')),
    primary key (exercise_id, muscle_group)
);

-- Plans

create table public.workout_plans (
    id uuid primary key default gen_random_uuid(),
    user_id uuid not null default auth.uid() references auth.users (id) on delete cascade,
    name text not null check (
        char_length(name) between 1 and 100 and name !~ '^\s|\s$|[[:cntrl:]]'
    ),
    split_type text not null check (
        split_type in ('push_pull_legs', 'upper_lower', 'full_body', 'body_part', 'freestyle')
    ),
    is_active boolean not null default false,
    -- The next day in the rotation. Null means the first day.
    next_day_id uuid,
    created_at timestamptz not null default now(),
    updated_at timestamptz not null default now(),
    unique (id, user_id)
);
create index workout_plans_user_idx on public.workout_plans (user_id);
create unique index workout_plans_one_active_idx on public.workout_plans (user_id)
    where is_active;

create table public.workout_plan_days (
    id uuid primary key default gen_random_uuid(),
    user_id uuid not null default auth.uid(),
    plan_id uuid not null,
    name text not null check (
        char_length(name) between 1 and 100 and name !~ '^\s|\s$|[[:cntrl:]]'
    ),
    position integer not null check (position > 0),
    created_at timestamptz not null default now(),
    foreign key (plan_id, user_id) references public.workout_plans (id, user_id)
        on delete cascade,
    unique (id, user_id),
    unique (id, plan_id),
    -- Checked at the end of each statement, so that one statement can reorder days.
    unique (plan_id, position) deferrable
);

alter table public.workout_plans
    add foreign key (next_day_id, id) references public.workout_plan_days (id, plan_id)
        on delete set null (next_day_id);

create table public.workout_plan_exercises (
    id uuid primary key default gen_random_uuid(),
    user_id uuid not null default auth.uid(),
    plan_day_id uuid not null,
    exercise_id uuid not null references public.exercises (id) on delete cascade,
    position integer not null check (position > 0),
    -- Intentions, not completed work. Strength only.
    target_sets integer check (target_sets > 0),
    target_reps integer check (target_reps > 0),
    created_at timestamptz not null default now(),
    foreign key (plan_day_id, user_id) references public.workout_plan_days (id, user_id)
        on delete cascade,
    unique (plan_day_id, position) deferrable
);
create index workout_plan_exercises_exercise_idx
    on public.workout_plan_exercises (exercise_id);

-- Workouts

create table public.workout_sessions (
    id uuid primary key default gen_random_uuid(),
    user_id uuid not null default auth.uid() references auth.users (id) on delete cascade,
    -- Where the workout came from, if it still exists. Both are null for an unplanned workout.
    plan_id uuid,
    plan_day_id uuid,
    -- Copies taken when the workout is created.
    split_type text,
    day_name text,
    -- The local date and time zone of the workout. Later profile changes do not move it.
    occurred_on date not null,
    timezone text not null,
    -- Null when the person did not record them.
    started_at timestamptz,
    duration_seconds integer check (duration_seconds > 0),
    status text not null default 'draft' check (status in ('draft', 'completed')),
    -- When the app recorded completion, not when the workout took place.
    completed_at timestamptz,
    notes text check (char_length(notes) between 1 and 5000),
    created_at timestamptz not null default now(),
    updated_at timestamptz not null default now(),
    foreign key (plan_id, user_id) references public.workout_plans (id, user_id)
        on delete set null (plan_id),
    foreign key (plan_day_id, user_id) references public.workout_plan_days (id, user_id)
        on delete set null (plan_day_id),
    unique (id, user_id),
    check ((status = 'completed') = (completed_at is not null)),
    check ((started_at at time zone timezone)::date = occurred_on)
);
create index workout_sessions_user_idx on public.workout_sessions (user_id, occurred_on desc);
create index workout_sessions_plan_idx on public.workout_sessions (plan_id);
create index workout_sessions_plan_day_idx on public.workout_sessions (plan_day_id);

create table public.workout_entries (
    id uuid primary key default gen_random_uuid(),
    user_id uuid not null default auth.uid(),
    session_id uuid not null,
    -- Required when the entry is created. Null later only if the exercise was removed.
    exercise_id uuid references public.exercises (id) on delete set null,
    -- Copies taken when the entry is created.
    exercise_name text not null,
    exercise_type text not null check (exercise_type in ('strength', 'cardio')),
    position integer not null check (position > 0),
    -- 'planned' is preloaded from a plan and says nothing about what was done.
    performance_state text not null default 'planned'
        check (performance_state in ('planned', 'performed', 'skipped')),
    duration_seconds integer check (duration_seconds > 0),
    -- The upper bound also excludes NaN, which Postgres sorts above every number.
    distance_meters numeric(9, 2) check (distance_meters between 0 and 1000000),
    created_at timestamptz not null default now(),
    foreign key (session_id, user_id) references public.workout_sessions (id, user_id)
        on delete cascade,
    unique (session_id, position) deferrable,
    unique (id, user_id),
    -- For strength_sets.
    unique (id, user_id, exercise_type, performance_state),
    constraint cardio_results_need_performed_cardio check (
        (duration_seconds is null and distance_meters is null)
        or (exercise_type = 'cardio' and performance_state = 'performed')
    )
);
create index workout_entries_exercise_idx on public.workout_entries (exercise_id);

-- The muscles worked, as they were when the exercise was marked performed. Written only by the
-- trigger below, so planned and skipped entries never appear here.
create table public.workout_entry_muscles (
    entry_id uuid not null,
    user_id uuid not null,
    muscle_group text not null references public.muscle_groups (key),
    involvement text not null check (involvement in ('primary', 'secondary')),
    primary key (entry_id, muscle_group),
    foreign key (entry_id, user_id) references public.workout_entries (id, user_id)
        on delete cascade
);
create index workout_entry_muscles_user_idx
    on public.workout_entry_muscles (user_id, muscle_group);

create table public.strength_sets (
    id uuid primary key default gen_random_uuid(),
    user_id uuid not null default auth.uid(),
    entry_id uuid not null,
    -- Constants. With the foreign key, they allow sets only on performed strength entries, and stop
    -- such an entry from changing while it has sets.
    entry_type text not null default 'strength' check (entry_type = 'strength'),
    entry_state text not null default 'performed' check (entry_state = 'performed'),
    set_number integer not null check (set_number > 0),
    reps integer not null check (reps > 0),
    -- Zero for bodyweight. The upper bound also excludes NaN.
    weight_kg numeric(7, 3) not null check (weight_kg between 0 and 9999),
    created_at timestamptz not null default now(),
    foreign key (entry_id, user_id, entry_type, entry_state)
        references public.workout_entries (id, user_id, exercise_type, performance_state)
        on delete cascade,
    unique (entry_id, set_number) deferrable
);

-- Triggers. They run as the caller unless marked otherwise, so row-level security applies inside.

create function private.touch_updated_at()
returns trigger
language plpgsql
set search_path = ''
as $$
begin
    new.updated_at := now();
    return new;
end;
$$;

create trigger touch_updated_at before update on public.workout_plans
    for each row execute function private.touch_updated_at();
create trigger touch_updated_at before update on public.workout_sessions
    for each row execute function private.touch_updated_at();

-- Deleting the next day of a rotation moves the pointer to the day after it.
create function private.move_next_day()
returns trigger
language plpgsql
set search_path = ''
as $$
begin
    update public.workout_plans p
    set next_day_id = (
        select d.id
        from public.workout_plan_days d
        where d.plan_id = old.plan_id and d.id <> old.id
        order by d.position < old.position, d.position
        limit 1
    )
    where p.id = old.plan_id and p.next_day_id = old.id;
    return old;
end;
$$;

create trigger move_next_day before delete on public.workout_plan_days
    for each row execute function private.move_next_day();

create function private.check_plan_exercise()
returns trigger
language plpgsql
set search_path = ''
as $$
declare
    v_type text;
begin
    select e.exercise_type into v_type
    from public.exercises e
    where e.id = new.exercise_id and (e.owner_id is null or e.owner_id = new.user_id);

    if v_type is null then
        raise exception 'unknown exercise' using errcode = 'foreign_key_violation';
    end if;
    if v_type <> 'strength' and (new.target_sets is not null or new.target_reps is not null) then
        raise exception 'sets and reps are for strength exercises'
            using errcode = 'check_violation';
    end if;
    return new;
end;
$$;

create trigger check_plan_exercise before insert or update on public.workout_plan_exercises
    for each row execute function private.check_plan_exercise();

create function private.check_session()
returns trigger
language plpgsql
set search_path = ''
as $$
begin
    if tg_op = 'INSERT' then
        new.plan_id := null;
        new.split_type := null;
        new.day_name := null;
        if new.plan_day_id is not null then
            select p.id, p.split_type, d.name
            into new.plan_id, new.split_type, new.day_name
            from public.workout_plan_days d
            join public.workout_plans p on p.id = d.plan_id
            where d.id = new.plan_day_id and d.user_id = new.user_id;
            if new.plan_id is null then
                raise exception 'unknown plan day' using errcode = 'foreign_key_violation';
            end if;
        end if;

        if new.timezone is null then
            select p.timezone into new.timezone from public.profiles p where p.id = new.user_id;
            new.timezone := coalesce(new.timezone, 'UTC');
        end if;
    end if;

    -- The same rule as private.check_profile().
    if (tg_op = 'INSERT' or new.timezone is distinct from old.timezone)
       and not exists (
           select 1 from pg_catalog.pg_timezone_names t
           where t.name = new.timezone and t.name ~ '^(UTC$|[A-Z][A-Za-z_]+/)'
       ) then
        raise exception 'unknown timezone' using errcode = 'check_violation';
    end if;

    if tg_op = 'UPDATE' and old.status = 'completed' then
        if new.status <> 'completed' then
            raise exception 'a completed workout can be edited but not reopened'
                using errcode = 'check_violation';
        end if;
        new.completed_at := old.completed_at;
    else
        new.completed_at := case when new.status = 'completed' then now() end;
    end if;
    return new;
end;
$$;

create trigger check_session before insert or update on public.workout_sessions
    for each row execute function private.check_session();

create function private.copy_exercise()
returns trigger
language plpgsql
set search_path = ''
as $$
begin
    select e.name, e.exercise_type
    into new.exercise_name, new.exercise_type
    from public.exercises e
    where e.id = new.exercise_id and (e.owner_id is null or e.owner_id = new.user_id);
    if not found then
        raise exception 'unknown exercise' using errcode = 'foreign_key_violation';
    end if;
    return new;
end;
$$;

create trigger copy_exercise before insert on public.workout_entries
    for each row execute function private.copy_exercise();

-- Runs as the owner because clients may only read workout_entry_muscles. It touches only the entry
-- that the caller was just allowed to write.
create function private.copy_muscles()
returns trigger
language plpgsql
security definer
set search_path = ''
as $$
begin
    if tg_op = 'UPDATE' then
        if new.performance_state = old.performance_state then
            return null;
        end if;
        delete from public.workout_entry_muscles m where m.entry_id = new.id;
    end if;
    if new.performance_state = 'performed' then
        insert into public.workout_entry_muscles (entry_id, user_id, muscle_group, involvement)
        select new.id, new.user_id, m.muscle_group, m.involvement
        from public.exercise_muscle_groups m
        where m.exercise_id = new.exercise_id;
    end if;
    return null;
end;
$$;

create trigger copy_muscles after insert or update of performance_state on public.workout_entries
    for each row execute function private.copy_muscles();

-- Permissions. The hosted project grants new public tables to the API roles by default, so start
-- from nothing. Signed-out callers and service_role get no access.

revoke all on
    public.muscle_groups, public.exercises, public.exercise_muscle_groups,
    public.workout_plans, public.workout_plan_days, public.workout_plan_exercises,
    public.workout_sessions, public.workout_entries, public.workout_entry_muscles,
    public.strength_sets
    from public, anon, authenticated, service_role;

grant select on
    public.muscle_groups, public.exercises, public.exercise_muscle_groups,
    public.workout_plans, public.workout_plan_days, public.workout_plan_exercises,
    public.workout_sessions, public.workout_entries, public.workout_entry_muscles,
    public.strength_sets
    to authenticated;

grant delete on
    public.exercise_muscle_groups,
    public.workout_plans, public.workout_plan_days, public.workout_plan_exercises,
    public.workout_sessions, public.workout_entries, public.strength_sets
    to authenticated;

-- Ids, owners, copies and timestamps are filled in by the database. Parents cannot be changed.
grant insert (name, exercise_type), update (name, archived)
    on public.exercises to authenticated;
grant insert (exercise_id, muscle_group, involvement), update (involvement)
    on public.exercise_muscle_groups to authenticated;
grant insert (name, split_type, is_active), update (name, split_type, is_active, next_day_id)
    on public.workout_plans to authenticated;
grant insert (plan_id, name, position), update (name, position)
    on public.workout_plan_days to authenticated;
grant insert (plan_day_id, exercise_id, position, target_sets, target_reps),
    update (exercise_id, position, target_sets, target_reps)
    on public.workout_plan_exercises to authenticated;
grant
    insert (plan_day_id, occurred_on, timezone, started_at, duration_seconds, status, notes),
    update (occurred_on, timezone, started_at, duration_seconds, status, notes)
    on public.workout_sessions to authenticated;
grant
    insert (
        session_id, exercise_id, position, performance_state, duration_seconds, distance_meters
    ),
    update (position, performance_state, duration_seconds, distance_meters)
    on public.workout_entries to authenticated;
grant insert (entry_id, set_number, reps, weight_kg), update (set_number, reps, weight_kg)
    on public.strength_sets to authenticated;

alter table public.muscle_groups enable row level security;
alter table public.exercises enable row level security;
alter table public.exercise_muscle_groups enable row level security;
alter table public.workout_plans enable row level security;
alter table public.workout_plan_days enable row level security;
alter table public.workout_plan_exercises enable row level security;
alter table public.workout_sessions enable row level security;
alter table public.workout_entries enable row level security;
alter table public.workout_entry_muscles enable row level security;
alter table public.strength_sets enable row level security;

-- Reference data and the catalog are readable by every verified user.
create policy read_verified on public.muscle_groups for select to authenticated
    using ((select private.is_verified_user()));

create policy read_catalog on public.exercises for select to authenticated
    using (owner_id is null and (select private.is_verified_user()));
create policy own_rows on public.exercises to authenticated
    using (owner_id = (select auth.uid()) and (select private.is_verified_user()))
    with check (owner_id = (select auth.uid()) and (select private.is_verified_user()));

-- Follows the exercise: readable when it is, changeable only by its owner.
create policy read_visible on public.exercise_muscle_groups for select to authenticated
    using (exists (select 1 from public.exercises e where e.id = exercise_id));
create policy own_rows on public.exercise_muscle_groups to authenticated
    using (exists (
        select 1 from public.exercises e
        where e.id = exercise_id and e.owner_id = (select auth.uid())
    ))
    with check (exists (
        select 1 from public.exercises e
        where e.id = exercise_id and e.owner_id = (select auth.uid())
    ));

create policy own_rows on public.workout_plans to authenticated
    using (user_id = (select auth.uid()) and (select private.is_verified_user()))
    with check (user_id = (select auth.uid()) and (select private.is_verified_user()));
create policy own_rows on public.workout_plan_days to authenticated
    using (user_id = (select auth.uid()) and (select private.is_verified_user()))
    with check (user_id = (select auth.uid()) and (select private.is_verified_user()));
create policy own_rows on public.workout_plan_exercises to authenticated
    using (user_id = (select auth.uid()) and (select private.is_verified_user()))
    with check (user_id = (select auth.uid()) and (select private.is_verified_user()));
create policy own_rows on public.workout_sessions to authenticated
    using (user_id = (select auth.uid()) and (select private.is_verified_user()))
    with check (user_id = (select auth.uid()) and (select private.is_verified_user()));
create policy own_rows on public.workout_entries to authenticated
    using (user_id = (select auth.uid()) and (select private.is_verified_user()))
    with check (user_id = (select auth.uid()) and (select private.is_verified_user()));
create policy own_rows on public.workout_entry_muscles for select to authenticated
    using (user_id = (select auth.uid()) and (select private.is_verified_user()));
create policy own_rows on public.strength_sets to authenticated
    using (user_id = (select auth.uid()) and (select private.is_verified_user()))
    with check (user_id = (select auth.uid()) and (select private.is_verified_user()));

-- Seeds: enough to exercise every split type. The ids are fixed so that later migrations can refer
-- to them.

insert into public.muscle_groups (key, name) values
    ('chest', 'Chest'),
    ('back', 'Back'),
    ('shoulders', 'Shoulders'),
    ('biceps', 'Biceps'),
    ('triceps', 'Triceps'),
    ('core', 'Core'),
    ('glutes', 'Glutes'),
    ('quadriceps', 'Quadriceps'),
    ('hamstrings', 'Hamstrings'),
    ('calves', 'Calves');

with seed (n, name, exercise_type, primary_muscles, secondary_muscles) as (
    values
        (1, 'Bench Press', 'strength', '{chest}'::text[], '{shoulders,triceps}'::text[]),
        (2, 'Overhead Press', 'strength', '{shoulders}', '{triceps}'),
        (3, 'Triceps Pushdown', 'strength', '{triceps}', '{}'),
        (4, 'Barbell Row', 'strength', '{back}', '{biceps}'),
        (5, 'Pull-Up', 'strength', '{back}', '{biceps}'),
        (6, 'Biceps Curl', 'strength', '{biceps}', '{}'),
        (7, 'Back Squat', 'strength', '{quadriceps,glutes}', '{hamstrings,core}'),
        (8, 'Romanian Deadlift', 'strength', '{hamstrings,glutes}', '{back}'),
        (9, 'Calf Raise', 'strength', '{calves}', '{}'),
        (10, 'Hanging Leg Raise', 'strength', '{core}', '{}'),
        (11, 'Running', 'cardio', '{quadriceps,calves}', '{hamstrings,glutes}'),
        (12, 'Cycling', 'cardio', '{quadriceps}', '{glutes,calves}')
), added as (
    insert into public.exercises (id, owner_id, name, exercise_type)
    select ('00000000-0000-4000-8000-' || lpad(n::text, 12, '0'))::uuid, null, name, exercise_type
    from seed
    returning id, name
)
insert into public.exercise_muscle_groups (exercise_id, muscle_group, involvement)
select a.id, m.muscle_group, m.involvement
from seed s
join added a on a.name = s.name
cross join lateral (
    select unnest(s.primary_muscles), 'primary'
    union all
    select unnest(s.secondary_muscles), 'secondary'
) m (muscle_group, involvement);
