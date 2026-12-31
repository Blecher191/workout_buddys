"""Issue or revoke an app invitation in the LOCAL stack. Only the product owner invites people.

Usage, from the repository root (standard library only, Python 3.13+):

    python scripts/invitations.py issue person@example.test
    python scripts/invitations.py revoke person@example.test

An invitation works once, for that email address, within seven days. Its secret is printed once and
cannot be recovered: only a digest is stored. Issuing again revokes the earlier open invitation.

This script cannot reach a hosted project. Hosted invitations need a separately approved procedure.
"""

import hashlib
import re
import secrets
import subprocess
import sys

import local_db

_SQL = {
    "issue": "select private.issue_app_invitation(:'email', decode(:'digest', 'hex'))",
    "revoke": "select private.revoke_app_invitation(:'email')",
}


def _query(command: str, **variables: str) -> str:
    # Inside our own container, so there is no address that could point at another database.
    args = ["docker", "exec", "-i", local_db.DB_CONTAINER, "psql", "-U", "postgres", "-XqAt"]
    args += ["-v", "ON_ERROR_STOP=1"]
    for name, value in variables.items():
        args += ["-v", f"{name}={value}"]
    result = subprocess.run(
        args,
        input=_SQL[command],
        capture_output=True,
        text=True,
        encoding="utf-8",
        env=local_db.child_env(),
    )
    if result.returncode != 0:
        raise SystemExit(f"The database refused the request. {result.stderr.strip()}")
    return result.stdout.strip()


def main(argv: list[str]) -> int:
    if len(argv) != 2 or argv[0] not in _SQL:
        raise SystemExit(__doc__)
    command, email = argv
    if not re.fullmatch(r"[^\s@]+@[^\s@]+\.[^\s@]+", email):
        raise SystemExit("That is not an email address.")
    local_db.verify_target()
    if command == "issue":
        secret = secrets.token_urlsafe(32)
        expires = _query("issue", email=email, digest=hashlib.sha256(secret.encode()).hexdigest())
        print(f"Invitation (shown once, expires {expires}):\n{secret}")
    else:
        print(f"Open invitations revoked: {_query('revoke', email=email)}")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main(sys.argv[1:]))
    except local_db.UnsafeTargetError as error:
        sys.exit(f"Refused: {error}")
