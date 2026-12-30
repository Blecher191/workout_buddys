"""The safeguards that keep tests and resets away from anything that is not local."""

import json

import local_db
import pytest
from local_db import UnsafeTargetError

LOCAL_STATUS = {
    "DB_URL": "postgresql://postgres:postgres@127.0.0.1:54322/postgres",
    "API_URL": "http://127.0.0.1:54321",
    "MAILPIT_URL": "http://127.0.0.1:54324",
    "ANON_KEY": "local-anon",
    "SERVICE_ROLE_KEY": "local-service",
}


def container(port, project=local_db.PROJECT_ID, api_port="54321", mail_port="54324"):
    return json.dumps(
        [
            {
                "Config": {"Labels": {"com.supabase.cli.project": project}},
                "NetworkSettings": {
                    "Ports": {
                        "5432/tcp": [{"HostIp": "0.0.0.0", "HostPort": port}],
                        "8000/tcp": [{"HostIp": "0.0.0.0", "HostPort": api_port}],
                        "8025/tcp": [{"HostIp": "0.0.0.0", "HostPort": mail_port}],
                    }
                },
            }
        ]
    )


@pytest.fixture
def fake_tools(monkeypatch, tmp_path):
    def configure(status=None, inspect=None):
        monkeypatch.setattr(local_db, "ROOT", tmp_path)
        monkeypatch.setattr(
            local_db, "supabase", lambda *a, **k: json.dumps({**LOCAL_STATUS, **(status or {})})
        )
        monkeypatch.setattr(local_db, "_run", lambda *a, **k: inspect or container("54322"))
        return tmp_path

    return configure


def test_accepts_the_local_stack(fake_tools):
    fake_tools()
    assert local_db.verify_target().api_url == LOCAL_STATUS["API_URL"]


@pytest.mark.parametrize(
    "status",
    [
        {"DB_URL": "postgresql://postgres:pw@db.abcdefghijklmnop.supabase.co:5432/postgres"},
        {"DB_URL": "postgresql://postgres:pw@aws-0-us-west-2.pooler.supabase.com:6543/postgres"},
        {"DB_URL": "postgresql://postgres:pw@127.0.0.1.example.com:54322/postgres"},
        {"DB_URL": "postgresql://postgres:pw@192.168.1.20:54322/postgres"},
        {"DB_URL": "postgresql://postgres:pw@127.0.0.1:54322/postgres?host=db.example.com"},
        {"DB_URL": "postgresql://postgres:pw@127.0.0.1/postgres"},
        {"API_URL": "https://abcdefghijklmnop.supabase.co"},
        {"API_URL": "http://127.0.0.1:54321@abcdefghijklmnop.supabase.co:443"},
        {"MAILPIT_URL": "https://mail.example.com:443"},
    ],
)
def test_rejects_addresses_that_are_not_local(fake_tools, status):
    fake_tools(status)
    with pytest.raises(UnsafeTargetError) as excinfo:
        local_db.verify_target()
    assert "pw" not in str(excinfo.value)


@pytest.mark.parametrize("name", ["DB_URL", "API_URL", "MAILPIT_URL"])
def test_rejects_a_local_port_that_is_not_our_container(fake_tools, name):
    # For example, an SSH tunnel to a hosted service listening on 127.0.0.1.
    port = str(local_db.urlsplit(LOCAL_STATUS[name]).port)
    fake_tools({name: LOCAL_STATUS[name].replace(port, "59999")})
    with pytest.raises(UnsafeTargetError, match="Port 59999 is not published"):
        local_db.verify_target()


@pytest.mark.parametrize(
    "foreign", [local_db.DB_CONTAINER, local_db.API_CONTAINER, local_db.MAIL_CONTAINER]
)
def test_rejects_another_projects_container(fake_tools, monkeypatch, foreign):
    fake_tools()

    def inspect(args, **kwargs):
        project = "something_else" if args[-1] == foreign else local_db.PROJECT_ID
        return container("54322", project=project)

    monkeypatch.setattr(local_db, "_run", inspect)
    with pytest.raises(UnsafeTargetError, match=f"{foreign} does not belong"):
        local_db.verify_target()


def test_rejects_a_checkout_linked_to_a_hosted_project(fake_tools):
    root = fake_tools()
    (root / "supabase" / ".temp").mkdir(parents=True)
    (root / "supabase" / ".temp" / "project-ref").write_text("abcdefghijklmnop")
    with pytest.raises(UnsafeTargetError, match="linked"):
        local_db.verify_target()


def test_a_rejected_target_is_never_reset(fake_tools, monkeypatch):
    fake_tools()
    commands = []

    def record(*args, **kwargs):
        commands.append(args)
        return json.dumps({**LOCAL_STATUS, "DB_URL": "postgresql://u:p@db.example.com:5432/x"})

    monkeypatch.setattr(local_db, "supabase", record)
    with pytest.raises(UnsafeTargetError):
        local_db.main(["reset"])
    assert all("reset" not in args for args in commands)


def test_stop_deletes_only_this_projects_data_and_never_from_a_linked_checkout(
    fake_tools, monkeypatch
):
    root = fake_tools()
    commands = []
    monkeypatch.setattr(local_db, "supabase", lambda *args, **kwargs: commands.append(args))
    local_db.main(["stop"])
    assert commands == [("stop", "--project-id", local_db.PROJECT_ID, "--no-backup")]

    commands.clear()
    (root / "supabase" / ".temp").mkdir(parents=True)
    (root / "supabase" / ".temp" / "project-ref").write_text("abcdefghijklmnop")
    with pytest.raises(UnsafeTargetError, match="linked"):
        local_db.main(["stop"])
    assert commands == []


def test_hosted_settings_do_not_reach_child_processes(monkeypatch):
    for name in ("SUPABASE_ACCESS_TOKEN", "SUPABASE_DB_PASSWORD", "SUPABASE_YES", "PGHOSTADDR"):
        monkeypatch.setenv(name, "synthetic")
    env = local_db.child_env()
    assert not [name for name in env if name.startswith(("SUPABASE_", "PG"))]
