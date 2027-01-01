# Backend

Python 3.13+ and FastAPI. Provides a health endpoint, invitation-only registration, sign-in and
private profiles (see [../docs/accounts.md](../docs/accounts.md)), and private groups (see
[../docs/groups.md](../docs/groups.md)). Workout routes come in later tasks
(see [../docs/project-plan.md](../docs/project-plan.md)).

## Setup

From the `backend` directory.

Windows (PowerShell):

```powershell
py -3.13 -m venv .venv
.venv\Scripts\Activate.ps1
pip install -r requirements-dev.txt
copy .env.example .env
```

macOS / Linux:

```sh
python3.13 -m venv .venv
source .venv/bin/activate
pip install -r requirements-dev.txt
cp .env.example .env
```

In PyCharm, set the project interpreter to the `.venv` you just created.

## Run

```sh
uvicorn app.main:app --reload
```

Then open <http://127.0.0.1:8000/health>. Expected response:
`{"status":"ok","environment":"development"}`. Interactive docs are at `/docs` unless
`APP_ENV=production`.

Account routes answer 503 until Supabase is configured. To use them, start the local stack described
in [../docs/database-dev.md](../docs/database-dev.md), then set `SUPABASE_URL` and
`SUPABASE_PUBLISHABLE_KEY` in `.env` to the `API_URL` and `PUBLISHABLE_KEY` that
`npx supabase status` prints.

## Check

```sh
ruff check .
ruff format --check .
pytest
```

These same commands run in CI (`.github/workflows/backend.yml`). Database and access-policy tests are
separate and need Docker: see [../docs/database-dev.md](../docs/database-dev.md).

## Configuration

Environment variables, or a local `.env` (ignored by git). See `.env.example`; only placeholder
values belong in that file.

| Variable | Values | Default |
|---|---|---|
| `APP_ENV` | `development`, `test`, `production` | `development` |
| `LOG_LEVEL` | `DEBUG`, `INFO`, `WARNING`, `ERROR` | `INFO` |
| `SUPABASE_URL` | The project's address. Required in production, with `https` | Empty |
| `SUPABASE_PUBLISHABLE_KEY` | The public key only. Secret and `service_role` keys are refused | Empty |
| `LOGIN_MIN_SECONDS` | 0 to 5. Minimum time for every sign-in answer | `0.5` |

## Dependencies

Direct dependencies are declared in `pyproject.toml`. `requirements.txt` pins the full resolved
runtime set and `requirements-dev.txt` adds pinned test and lint tools. To refresh the pins,
install the `pyproject.toml` dependencies into a clean virtual environment, run
`pip freeze --all`, and update both files (keeping dev-only packages in `requirements-dev.txt`).
