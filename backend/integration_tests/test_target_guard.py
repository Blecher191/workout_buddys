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


@pytest.mark.parametrize("described", ["[]", "[{}]", "{}", "not json", "[null]"])
def test_rejects_a_container_docker_does_not_fully_describe(fake_tools, described):
    fake_tools(inspect=described)
    with pytest.raises(UnsafeTargetError, match="is incomplete"):
        local_db.verify_target()


@pytest.mark.parametrize("missing", ["Labels", "Ports"])
def test_rejects_a_container_without_labels_or_ports(fake_tools, missing):
    info = json.loads(container("54322"))
    info[0]["Config" if missing == "Labels" else "NetworkSettings"][missing] = None
    fake_tools(inspect=json.dumps(info))
    with pytest.raises(UnsafeTargetError, match="does not belong|not published"):
        local_db.verify_target()


@pytest.mark.parametrize(
    ("name", "text"),
    [
        ("config.jsonc", '{"project_id": "x", "remotes": {"production": {}}}'),
        ("config.jsonc", '{"site_url": "http://127.0.0.1:3000", /* hosted */ "remotes" : {}}'),
        ("config.json", '{"remotes": {}}'),
        # The same key, spelled with a JSON escape.
        ("config.json", r'{"project_id": "x", "remot\u0065s": {"production": {}}}'),
        ("config.jsonc", r'{"project_id": "x", "remot\u0065s": {"production": {}}}'),
        # Not readable, so not provably local.
        ("config.jsonc", '{"project_id": "x"'),
        ("config.json", "[]"),
        ("config.toml", 'project_id = "x"'),
    ],
)
def test_rejects_configuration_for_a_hosted_project(fake_tools, name, text):
    root = fake_tools()
    (root / "supabase").mkdir()
    (root / "supabase" / name).write_text(text)
    with pytest.raises(UnsafeTargetError, match=name):
        local_db.verify_target()


def test_accepts_the_committed_configuration(fake_tools):
    # Its comments mention "remotes", which must not count.
    text = (local_db.ROOT / "supabase" / "config.jsonc").read_text(encoding="utf-8")
    assert '"remotes"' in text
    root = fake_tools()
    (root / "supabase").mkdir()
    (root / "supabase" / "config.jsonc").write_text(text, encoding="utf-8")
    assert local_db.verify_target().api_url == LOCAL_STATUS["API_URL"]


def test_accepts_comments_trailing_commas_and_lookalike_text(fake_tools):
    root = fake_tools()
    (root / "supabase").mkdir()
    (root / "supabase" / "config.jsonc").write_text(
        '{"url": "http://127.0.0.1", // "remotes": {}\n'
        '"note": "\\"remotes\\": , } /* text */", "list": [1, 2, /* end */ ], }'
    )
    assert local_db.verify_target().api_url == LOCAL_STATUS["API_URL"]


@pytest.mark.parametrize("link_file", ["project-ref", "linked-project.json", "pooler-url"])
def test_rejects_a_checkout_linked_to_a_hosted_project(fake_tools, link_file):
    root = fake_tools()
    (root / "supabase" / ".temp").mkdir(parents=True)
    (root / "supabase" / ".temp" / link_file).write_text("abcdefghijklmnop")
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
