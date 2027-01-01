# Local database and authorization tests

A disposable Supabase stack (Postgres 17, Auth, Data API and a local mail catcher) for developing and testing database work. It runs in Docker on your machine or in CI.

**Local and test use only.** Never point these tools at a hosted project, and never load real data. Hosted changes need explicit product-owner approval, however well something works locally.

## Prerequisites

| Tool | Version | Notes |
| --- | --- | --- |
| Docker | A running Docker-compatible engine | About 3 GB of images on first start |
| Node.js with npm | 20 or newer | Only used to run the pinned Supabase CLI |
| Python | 3.13 | Same as the backend |

The Supabase CLI is pinned in the root `package.json` and `package-lock.json`. `npm ci` installs it into this checkout; do not install it globally.

### Windows

1. WSL 2, checked with `wsl --status`.
2. Docker Desktop with the WSL 2 backend enabled, or another Docker-compatible engine. Start it before running the commands below.
3. Node.js and Python 3.13 (`py -3.13 --version`).

These are system-wide installs, so each machine's owner decides on them. Without them, rely on the `db-integration` job in CI, which runs the same commands. The Windows steps have not been tested yet; CI and a Linux container have.

## Set up

From the repository root. On Windows, use `py -3.13 -m venv backend\.venv` and `backend\.venv\Scripts\Activate.ps1`.

```sh
npm ci --ignore-scripts
python3.13 -m venv backend/.venv
source backend/.venv/bin/activate
pip install -r backend/requirements-integration.txt
```

## Use

```sh
python scripts/local_db.py start    # start the stack
python scripts/local_db.py reset    # rebuild the database from supabase/migrations
python scripts/local_db.py test     # run the integration tests; extra arguments go to pytest
python scripts/local_db.py status   # check the target and show local addresses
python scripts/local_db.py stop     # stop, and delete all local data
```

Confirmation emails are captured at <http://127.0.0.1:54324> and never delivered.

`reset` and `stop` delete local data without asking. That is intended: everything here must be reproducible from the repository.

## How non-local targets are rejected

`scripts/local_db.py` checks the target before a reset and before any test runs. It refuses to continue unless:

- the checkout is not linked to a hosted project;
- the database, API and mail addresses are all loopback addresses, with no connection overrides;
- the database, API and mail ports are the ones published by this project's own containers, so a tunnel to a hosted service on `127.0.0.1` is rejected.

The tests then compare the Postgres cluster identifier over the connection with the one inside the container before their first write. Child processes never receive `SUPABASE_*` or `PG*` variables from your shell, except the image registry override below.

`stop` also refuses to run in a linked checkout, and deletes data for this project's local stack only.

Use this script rather than calling `supabase` directly. The CLI on its own does not make these checks.

## Tests

| File in `backend/integration_tests/` | Covers |
| --- | --- |
| `test_target_guard.py` | The rejections above |
| `test_auth_rls_harness.py` | Real sign-up, email confirmation and sign-in; cross-user access denied through the Data API |
| `test_admission.py` | Who can get an account: invitations, tickets, the 100-account limit, concurrency and rollback |
| `test_profiles.py` | Private profiles through the Data API |
| `test_workouts.py` | Private plans and workouts as two signed-in people: isolation, constraints, preserved history and deletion |
| `test_groups.py` | Groups, members and invitations: rules, deleting accounts, races with a controlled order, limits on guessing, and direct calls |
| `test_permissions.py` | The exact permissions of the API roles, and migrating a database that already has data |
| `test_registration.py` | The FastAPI routes with real Auth: the whole flow, privacy, timing, and a search for leaked secrets |

They are separate from `backend/tests`, so the required `checks` job does not need Docker.

**Test identities.** `auth.verified_user()` creates a real account through an invitation, sign-up, the captured email and sign-in. Every identity is random and uses `@example.test`. Accounts and invitations are deleted after each test. Signing up without an invitation ticket fails, in tests too.

**Rules for new tests.** Prove access rules as signed-in users through the API. `db` is a privileged connection: use it to prepare data and check results, never as evidence that a policy works.

The admission prototype from issue #11 has been replaced by the migrations. Its tests now run against them. See [accounts.md](accounts.md).

## Migrations and the hosted project

Application migrations go in `supabase/migrations/` and belong to Builder. The hosted project is connected to this repository through Supabase's GitHub integration. The Senior SWE reported turning off its "Deploy to production" setting on 2026-12-30; leave it off, because it would apply new migrations when they reach `main`. The product owner must approve each hosted database change before it is applied. Approving or merging a pull request is not that approval.

## Troubleshooting

- **"docker was not found" or cannot connect:** start Docker, then retry.
- **An image fails to download:** choose another registry, for example `SUPABASE_INTERNAL_IMAGE_REGISTRY=docker.io`, then run `start` again.
- **A port is already in use:** the stack needs 54321, 54322 and 54324. Stop whatever is using them, or another local Supabase project.
- **"Refused: ...":** the target could not be proven local. Fix the cause; do not work around the check.
- **Untrusted networks:** the CLI publishes these ports on all network interfaces, with publicly known development keys. Use a firewall or stop the stack on shared networks.
