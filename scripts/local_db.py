"""Manage the local Supabase stack, and refuse to touch anything that is not local.

Usage, from the repository root (standard library only, Python 3.13+):

    python scripts/local_db.py start | reset | status | verify | stop | test [pytest args]

`verify_target` is also the safety check the integration tests run before they write anything.
"""

import json
import os
import re
import shutil
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parents[1]
PROJECT_ID = "workout_buddys"
DB_CONTAINER = f"supabase_db_{PROJECT_ID}"
API_CONTAINER = f"supabase_kong_{PROJECT_ID}"
# The CLI still names the mail container after Inbucket, although it runs Mailpit.
MAIL_CONTAINER = f"supabase_inbucket_{PROJECT_ID}"
LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "::1"}
# What the CLI leaves in supabase/.temp when a checkout is linked to a hosted project.
LINK_FILES = ("project-ref", "linked-project.json", "pooler-url")
# In JSONC: a string, which is kept, or a comment or trailing comma, which is dropped.
JSON_STRING_OR_COMMENT = re.compile(r'("(?:\\.|[^"\\])*")|//[^\n]*|/\*.*?\*/', re.DOTALL)
JSON_STRING_OR_TRAILING_COMMA = re.compile(r'("(?:\\.|[^"\\])*")|,(?=\s*[}\]])')

# Synthetic invitation secrets start with this marker, so leaked ones can be found by pattern.
CANARY_PREFIX = "wbinv" + "_canary_"
CANARY_PATTERN = re.compile(re.escape(CANARY_PREFIX) + r"[A-Za-z0-9_-]{20,}")


class UnsafeTargetError(RuntimeError):
    """The database about to be used is not provably the local, disposable one."""


@dataclass(frozen=True)
class LocalStack:
    api_url: str
    mail_url: str
    db_url: str = field(repr=False)
    anon_key: str = field(repr=False)
    service_role_key: str = field(repr=False)


def child_env() -> dict[str, str]:
    """The environment for child processes, without anything that could select another target."""
    env = {
        name: value
        for name, value in os.environ.items()
        if not name.upper().startswith(("SUPABASE_", "PG"))
    }
    # Image registry override: some networks cannot reach the default registry.
    if registry := os.environ.get("SUPABASE_INTERNAL_IMAGE_REGISTRY"):
        env["SUPABASE_INTERNAL_IMAGE_REGISTRY"] = registry
    env["DO_NOT_TRACK"] = "1"
    return env


def _run(args: list[str], *, capture: bool = False) -> str:
    executable = shutil.which(args[0])
    if executable is None:
        raise SystemExit(f"'{args[0]}' was not found. See docs/database-dev.md for prerequisites.")
    result = subprocess.run(
        [executable, *args[1:]],
        cwd=ROOT,
        env=child_env(),
        stdout=subprocess.PIPE if capture else None,
        stderr=subprocess.PIPE if capture else None,
        text=True,
        encoding="utf-8",
    )
    if result.returncode != 0:
        detail = (result.stderr or "").strip()
        raise SystemExit(f"{' '.join(args[:4])} failed ({result.returncode}). {detail}".strip())
    return result.stdout or ""


def supabase(*args: str, capture: bool = False) -> str:
    # --no-install: use only the version pinned in package-lock.json, never a download.
    return _run(["npx", "--no-install", "supabase", *args], capture=capture)


def parse_jsonc(text: str):
    for pattern in (JSON_STRING_OR_COMMENT, JSON_STRING_OR_TRAILING_COMMA):
        text = pattern.sub(lambda match: match[1] or " ", text)
    return json.loads(text)


def refuse_linked_project() -> None:
    if any((ROOT / "supabase" / ".temp" / name).exists() for name in LINK_FILES):
        raise UnsafeTargetError(
            "This checkout is linked to a hosted Supabase project. Run 'npx supabase unlink' first."
        )
    for name in ("config.jsonc", "config.json"):
        path = ROOT / "supabase" / name
        if path.exists():
            # Parsed, not searched, so that an escaped spelling of a key cannot hide it.
            try:
                config = parse_jsonc(path.read_text(encoding="utf-8-sig"))
            except ValueError as error:
                raise UnsafeTargetError(f"supabase/{name} could not be read as JSON.") from error
            if not isinstance(config, dict):
                raise UnsafeTargetError(f"supabase/{name} is not a configuration object.")
            if "remotes" in config:
                raise UnsafeTargetError(f"supabase/{name} configures a hosted project (remotes).")
    if (ROOT / "supabase" / "config.toml").exists():
        raise UnsafeTargetError("Unexpected supabase/config.toml. This project uses config.jsonc.")


def require_loopback(name: str, url: str) -> int:
    """Return the port of a loopback URL. Never include the URL in errors: it may hold secrets."""
    parts = urlsplit(url)
    if parts.hostname not in LOOPBACK_HOSTS or parts.port is None:
        raise UnsafeTargetError(f"{name} is not a local address with an explicit port.")
    if parts.query or parts.fragment:
        # libpq accepts ?host= and ?hostaddr= overrides here.
        raise UnsafeTargetError(f"{name} has unexpected connection parameters.")
    return parts.port


def require_container_port(container: str, internal_port: int, expected_port: int) -> None:
    try:
        info = json.loads(_run(["docker", "inspect", container], capture=True))[0]
        project = (info["Config"]["Labels"] or {}).get("com.supabase.cli.project")
        bindings = (info["NetworkSettings"]["Ports"] or {}).get(f"{internal_port}/tcp") or []
        published = {binding["HostPort"] for binding in bindings}
    except (ValueError, LookupError, TypeError, AttributeError) as error:
        raise UnsafeTargetError(f"Docker's description of {container} is incomplete.") from error
    if project != PROJECT_ID:
        raise UnsafeTargetError(f"{container} does not belong to this project.")
    if str(expected_port) not in published:
        raise UnsafeTargetError(f"Port {expected_port} is not published by {container}.")


def container_system_identifier() -> str:
    """The unique id of the Postgres cluster inside our container, read without the network."""
    query = "select system_identifier from pg_control_system()"
    command = ["docker", "exec", DB_CONTAINER, "psql", "-U", "postgres", "-Atc", query]
    return _run(command, capture=True).strip()


def verify_target() -> LocalStack:
    """Return the running local stack, or raise if any part of it might not be local.

    A loopback address alone is not proof: a tunnel to a hosted database also looks local. So the
    ports must be the ones published by this project's own containers. Callers that open a database
    connection should also compare `container_system_identifier()` over that connection.
    """
    refuse_linked_project()
    status = json.loads(supabase("status", "--output", "json", capture=True))
    db_port = require_loopback("DB_URL", status["DB_URL"])
    api_port = require_loopback("API_URL", status["API_URL"])
    mail_port = require_loopback("MAILPIT_URL", status["MAILPIT_URL"])
    require_container_port(DB_CONTAINER, 5432, db_port)
    require_container_port(API_CONTAINER, 8000, api_port)
    require_container_port(MAIL_CONTAINER, 8025, mail_port)
    return LocalStack(
        api_url=status["API_URL"],
        mail_url=status["MAILPIT_URL"],
        db_url=status["DB_URL"],
        anon_key=status["ANON_KEY"],
        service_role_key=status["SERVICE_ROLE_KEY"],
    )


def run_tests(args: list[str]) -> int:
    """Run the integration tests, then check that their output contains no invitation secret."""
    command = [sys.executable, "-m", "pytest", "integration_tests", "-W", "error", *args]
    process = subprocess.Popen(
        command,
        cwd=ROOT / "backend",
        env=child_env(),
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
    )
    leaked = False
    for line in process.stdout:
        redacted, count = CANARY_PATTERN.subn("[REDACTED INVITATION SECRET]", line)
        leaked = leaked or count > 0
        print(redacted, end="", flush=True)
    code = process.wait()
    if leaked:
        print("FAILED: test output contained a synthetic invitation secret.", file=sys.stderr)
        return code or 1
    return code


def main(argv: list[str]) -> int:
    command, *rest = argv or ["help"]
    if command != "test" and rest:
        raise SystemExit("Only 'test' takes extra arguments.")
    if command == "start":
        refuse_linked_project()
        # Output is captured because the CLI prints the local keys.
        supabase("start", capture=True)
        print(f"Local stack is running at {verify_target().api_url}")
    elif command == "reset":
        verify_target()
        supabase("db", "reset")
        verify_target()
    elif command in {"status", "verify"}:
        stack = verify_target()
        print(f"Verified local target. API {stack.api_url}, email {stack.mail_url}")
    elif command == "stop":
        # Deletes the local data volume too. The database is disposable by design. The full target
        # check needs a healthy stack, which cleanup cannot rely on, so name the project instead.
        refuse_linked_project()
        supabase("stop", "--project-id", PROJECT_ID, "--no-backup")
    elif command == "test":
        verify_target()
        return run_tests(rest)
    else:
        raise SystemExit(__doc__)
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main(sys.argv[1:]))
    except UnsafeTargetError as error:
        sys.exit(f"Refused: {error}")
