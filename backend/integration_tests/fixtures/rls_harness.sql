-- Test-only. Applied and removed by the integration tests, never a migration.
-- Proves that the local Auth and Data API enforce row-level security for real users.
create table public.harness_notes (
    id uuid primary key default gen_random_uuid(),
    owner_id uuid not null default auth.uid(),
    body text not null
);

alter table public.harness_notes enable row level security;

grant select, insert, update, delete on public.harness_notes to authenticated;
grant select on public.harness_notes to service_role;

create policy harness_owner on public.harness_notes
    for all to authenticated
    using (owner_id = (select auth.uid()))
    with check (owner_id = (select auth.uid()));
