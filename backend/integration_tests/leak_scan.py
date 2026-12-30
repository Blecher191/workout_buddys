"""Search everything the local stack stores or logs for a value that must not be there."""

import base64
import json
import subprocess

import local_db


def encoded_forms(value: str) -> list[str]:
    raw = value.encode()
    forms = {value, raw.hex(), raw.hex().upper()}
    for encode in (base64.b64encode, base64.urlsafe_b64encode):
        for offset in range(3):
            # The part of the encoding that is the same whatever surrounds the value.
            encoded = encode(b"\0" * offset + raw).decode().rstrip("=")
            forms.add(encoded[4 if offset else 0 : -2])
    return sorted(forms)


def _docker(*args: str) -> str:
    result = subprocess.run(
        ["docker", *args],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=local_db.child_env(),
    )
    assert result.returncode == 0, f"docker {args[0]} failed ({result.returncode})"
    return result.stdout


def locations(value: str, stack, http) -> set[str]:
    """Where the value appears, in any encoding. Returns names only, never the value."""
    forms = encoded_forms(value)
    found = set()

    # Every row of every schema, including auth.
    dump = _docker(
        "exec", local_db.DB_CONTAINER, "pg_dump", "-U", "supabase_admin", "--data-only", "postgres"
    )
    table = "database dump"
    for line in dump.splitlines():
        if line.startswith("COPY "):
            table = line.split()[1]
        if any(form in line for form in forms):
            found.add(f"table {table}")

    # The data directory also holds the write-ahead log and rows that were rolled back or deleted.
    # Searched here rather than in the container, whose grep takes over ten seconds.
    _docker(
        *("exec", local_db.DB_CONTAINER, "psql", "-U", "supabase_admin", "-d", "postgres"),
        *("-c", "checkpoint"),
    )
    archive = subprocess.run(
        ["docker", "exec", local_db.DB_CONTAINER, "tar", "-cf", "-", "/var/lib/postgresql/data"],
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        env=local_db.child_env(),
    )
    # 1: a file changed or vanished while it was being read, which is normal for a live server.
    assert archive.returncode in (0, 1), "could not read the database files"
    assert b"pg_wal/" in archive.stdout and b"PG_VERSION" in archive.stdout
    if any(form.encode() in archive.stdout for form in forms):
        found.add("database files")

    names = _docker(
        *("ps", "-a", "--filter", f"label=com.supabase.cli.project={local_db.PROJECT_ID}"),
        *("--format", "{{.Names}}"),
    ).split()
    assert local_db.DB_CONTAINER in names
    for name in names:
        logs = _docker("logs", name)
        if any(form in logs for form in forms):
            found.add(f"logs {name}")

    messages = http.get(f"{stack.mail_url}/api/v1/messages", params={"limit": 1000}).json()
    for summary in messages["messages"]:
        message = http.get(f"{stack.mail_url}/api/v1/message/{summary['ID']}").json()
        if any(form in json.dumps(message) for form in forms):
            found.add("captured email")
    return found
