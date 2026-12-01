# ruff: noqa: S603, S607
"""Deploy-file checks for the ERP v2 dedicated cluster (D1, PR-1).

Pure text/structure checks always run; the `docker compose config` checks
run only where the docker CLI with Compose >= 2.24.4 is available (CI
runners have it) and skip otherwise. The backup script is exercised end to
end with stub binaries, no Docker and no PostgreSQL.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import stat
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
DEPLOY = ROOT / "deploy"
DBDIR = DEPLOY / "erp-v2-db"
SCRIPTS = ROOT / "scripts"
DB_COMPOSE = DEPLOY / "docker-compose.erp-v2-db.yml"
OVERRIDE = DEPLOY / "docker-compose.candidate.separated.yml"
BASE = DEPLOY / "docker-compose.candidate.yml"
BACKUP = SCRIPTS / "backup_erp_v2_db.sh"

NEW_FILES = [
    DB_COMPOSE,
    OVERRIDE,
    DBDIR / "postgresql.conf",
    DBDIR / "pg_hba.conf",
    DBDIR / "role-closure.sql",
    DBDIR / "create-database.sql",
    DBDIR / "erp-v2-db-backup.service",
    DBDIR / "erp-v2-db-backup.timer",
    SCRIPTS / "verify_db_separation.sql",
    SCRIPTS / "verify_db_separation.sh",
    BACKUP,
    ROOT / "docs" / "erp-v2-db.md",
]

NINE_ROLES = {
    "app_admin",
    "app_user",
    "platform_api",
    "outbox_dispatcher",
    "platform_outbox_dispatcher",
    "erp_billing_opening_writer",
    "erp_owner",
    "erp_v2_runtime",
    "erp_v2_platform",
}


def _text(path: Path) -> str:
    return path.read_text()


def test_db_image_is_alpine_postgres16_pinned_by_digest() -> None:
    m = re.search(r"image:\s*\$\{ERP_V2_DB_IMAGE:-(?P<img>[^}]+)\}", _text(DB_COMPOSE))
    assert m, "image default not found"
    img = m["img"]
    assert re.fullmatch(r"postgres:16\.(\d+)-alpine[0-9.]*@sha256:[0-9a-f]{64}", img), img
    assert int(re.match(r"postgres:16\.(\d+)", img)[1]) >= 4  # type: ignore[index]
    assert "bookworm" not in img and "debian" not in img


def test_db_service_has_no_published_ports_and_internal_network_only() -> None:
    text = _text(DB_COMPOSE)
    assert not re.search(r"^\s*ports\s*:", text, re.M)
    assert not re.search(r"^\s*expose\s*:", text, re.M)
    block = text.split("  erp_v2_db:")[1].split("\nsecrets:")[0]
    nets = re.findall(r"^\s+networks:\n((?:\s+- .+\n)+)", block, re.M)
    assert len(nets) == 1
    assert [n.strip() for n in nets[0].splitlines()] == ["- erp_v2_internal"]
    assert re.search(r"erp_v2_internal:\n\s+name: erp_v2_internal\n\s+internal: true", text)
    assert "POSTGRES_PASSWORD_FILE" in text
    assert not re.search(r"POSTGRES_PASSWORD:", text)
    assert "dotmac_default" not in text


def test_override_replaces_networks_and_ports() -> None:
    text = _text(OVERRIDE)
    assert "networks: !override" in text
    assert "ports: !override" in text
    assert text.count('"127.0.0.1:8013:8000"') == 1
    svc = text.split("networks:\n  # Dropped")[0]
    assert "- erp_v2_edge" in svc and "- erp_v2_internal" in svc
    assert "- dotmac_default" not in svc


def test_base_candidate_compose_unchanged_shape() -> None:
    # main must stay deployable on the shared cluster: base still uses it.
    text = _text(BASE)
    assert "- dotmac_default" in text
    assert "erp_v2_internal" not in text and "erp_v2_edge" not in text


def test_closure_has_the_nine_roles_and_no_passwords() -> None:
    sql = _text(DBDIR / "role-closure.sql")
    rows = set(re.findall(r"^\s+\('([a-z_0-9]+)',\s+(?:true|false),", sql, re.M))
    assert rows == NINE_ROLES
    assert not re.search(r"\bPASSWORD\b", re.sub(r"--.*", "", sql), re.I)
    code = re.sub(r"--.*", "", sql)
    assert "NOCREATEROLE" in code
    assert "CREATEROLE" not in code.replace("NOCREATEROLE", "")
    assert "REVOKE ALL ON DATABASE erp_v2 FROM PUBLIC" in sql
    assert "GRANT CONNECT ON DATABASE erp_v2 TO erp_v2_runtime, erp_v2_platform" in sql
    for line in (
        "app_admin    TO erp_owner",
        "app_user     TO erp_owner",
        "app_user     TO erp_v2_runtime",
        "platform_api TO erp_v2_platform",
    ):
        assert line in sql


def test_create_database_matches_old_cluster_shape() -> None:
    sql = _text(DBDIR / "create-database.sql")
    for frag in (
        "OWNER erp_owner",
        "TEMPLATE template0",
        "ENCODING 'UTF8'",
        "LOCALE_PROVIDER libc",
        "LC_COLLATE 'en_US.utf8'",
        "LC_CTYPE 'en_US.utf8'",
    ):
        assert frag in sql


def test_pg_hba_is_per_pair_then_reject() -> None:
    lines = [
        ln.split() for ln in _text(DBDIR / "pg_hba.conf").splitlines() if ln.strip() and not ln.lstrip().startswith("#")
    ]
    assert lines[0][:3] == ["local", "all", "postgres"] and lines[0][-1] == "trust"
    host = lines[1]
    assert host[:2] == ["host", "erp_v2"]
    assert host[2] == "erp_owner,erp_v2_runtime,erp_v2_platform"
    assert host[3:] == ["samenet", "scram-sha-256"]
    assert lines[-1] == ["host", "all", "all", "all", "reject"]
    assert "trust" not in {ln[-1] for ln in lines[1:]}


def test_postgresql_conf_logs_connections() -> None:
    conf = _text(DBDIR / "postgresql.conf")
    assert re.search(r"^log_connections\s*=\s*on", conf, re.M)
    assert re.search(r"^shared_buffers\s*=\s*256MB", conf, re.M)
    assert "hba_file = '/etc/erp-v2-db/pg_hba.conf'" in conf


def test_verifier_is_read_only() -> None:
    sql = _text(SCRIPTS / "verify_db_separation.sql")
    code = re.sub(r"--.*", "", sql)
    assert "BEGIN READ ONLY" in code
    assert not re.search(r"\b(INSERT|UPDATE|DELETE|CREATE|ALTER|DROP|GRANT|REVOKE)\b", code)


def test_no_secrets_or_estate_addresses_in_new_files() -> None:
    ip = re.compile(r"\b(?:\d{1,3}\.){3}\d{1,3}\b")
    allowed_ips = {"127.0.0.1"}
    for path in NEW_FILES:
        text = _text(path)
        found = set(ip.findall(text)) - allowed_ips
        assert not found, f"{path.name}: IP literal(s) {found}"
        assert not re.search(r"(?i)password\s*[:=]\s*['\"]?[A-Za-z0-9+/]{8,}", text), path
        assert "BEGIN PRIVATE KEY" not in text


def test_scripts_are_executable_and_parse() -> None:
    for sh in (BACKUP, SCRIPTS / "verify_db_separation.sh"):
        assert sh.stat().st_mode & stat.S_IXUSR, sh
        subprocess.run(["bash", "-n", str(sh)], check=True)


def test_backup_is_new_and_v1_script_not_extended() -> None:
    text = _text(BACKUP)
    assert "backup_erp_db.sh" in text  # only in the comment explaining why
    assert not (SCRIPTS / "backup_erp_db.sh").exists()
    assert not re.search(r"\b(rclone\s+(sync|delete|purge|deletefile))\b", text)


# --- docker compose config (skipped where compose is unavailable) ----------


def _compose_ok() -> bool:
    if not shutil.which("docker"):
        return False
    try:
        out = subprocess.run(
            ["docker", "compose", "version", "--short"],
            capture_output=True,
            text=True,
            check=True,
        ).stdout.strip()
        parts = [int(p) for p in re.findall(r"\d+", out)[:3]]
        return parts >= [2, 24, 4]
    except Exception:
        return False


needs_compose = pytest.mark.skipif(not _compose_ok(), reason="docker compose >= 2.24.4 not available")

_ENV = {
    "ERP_V2_IMAGE": "example.invalid/erp:test",
    "ERP_V2_DATABASE_URL": "postgresql://u@erp_v2_db/erp_v2",
    "PLATFORM_ROOT_DOMAIN": "example.invalid",
    "TRUSTED_HOSTS": "example.invalid",
    "JWT_SECRET": "x",
    "SESSION_HASH_SECRET": "x",
    "CSRF_SECRET": "x",
}


def _config(*files: Path) -> dict:
    cmd = ["docker", "compose"]
    for f in files:
        cmd += ["-f", str(f)]
    cmd += ["config", "--format", "json"]
    env = {**os.environ, **_ENV, "ERP_V2_DB_PASSWORD_FILE": str(DB_COMPOSE)}
    out = subprocess.run(cmd, capture_output=True, text=True, check=True, env=env)
    return json.loads(out.stdout)


@needs_compose
def test_compose_db_file_config() -> None:
    cfg = _config(DB_COMPOSE)
    db = cfg["services"]["erp_v2_db"]
    assert "ports" not in db
    assert set(db["networks"]) == {"erp_v2_internal"}
    assert cfg["networks"]["erp_v2_internal"]["internal"] is True


@needs_compose
def test_compose_separated_app_is_not_on_dotmac_default() -> None:
    cfg = _config(BASE, DB_COMPOSE, OVERRIDE)
    app = cfg["services"]["erp_v2_app"]
    assert set(app["networks"]) == {"erp_v2_edge", "erp_v2_internal"}
    assert len(app["ports"]) == 1
    p = app["ports"][0]
    assert (p["host_ip"], p["published"], p["target"]) == ("127.0.0.1", "8013", 8000)
    assert "dotmac_default" not in cfg["networks"]
    assert "ports" not in cfg["services"]["erp_v2_db"]


@needs_compose
def test_compose_base_alone_still_on_dotmac_default() -> None:
    cfg = _config(BASE)
    assert set(cfg["services"]["erp_v2_app"]["networks"]) == {"dotmac_default"}


# --- backup script behaviour (stub binaries) --------------------------------


@pytest.fixture
def sandbox(tmp_path: Path) -> dict:
    bindir = tmp_path / "bin"
    bindir.mkdir()
    stubs = {
        # flock may be missing (macOS): always succeed.
        "flock": "#!/bin/sh\nexit 0\n",
        "pg_dump": '#!/bin/sh\n[ -n "$FAIL_DUMP" ] && exit 3\nprintf "PGDMP-fake-dump"\n',
        "pg_dumpall": '#!/bin/sh\nprintf "CREATE ROLE erp_owner;\\nALTER ROLE erp_owner WITH LOGIN;\\n"\n'
        '[ -n "$LEAK_HASH" ] && printf "ALTER ROLE x PASSWORD '
        "'SCRAM-SHA-256$4096:abc';\\n\"\nexit 0\n",
        "pg_restore": '#!/bin/sh\ncat >/dev/null\n[ -n "$FAIL_RESTORE" ] && exit 4\nexit 0\n',
    }
    for name, body in stubs.items():
        p = bindir / name
        p.write_text(body)
        p.chmod(0o755)
    off = tmp_path / "offhost"
    off.mkdir()
    env = {
        "PATH": f"{bindir}:{os.environ['PATH']}",
        "ERP_V2_BACKUP_DIR": str(tmp_path / "backups"),
        "ERP_V2_DB_EXEC": "env",
        "ERP_V2_BACKUP_OFFHOST_METHOD": "path",
        "ERP_V2_BACKUP_OFFHOST_TARGET": str(off),
    }
    return {"env": env, "dir": tmp_path / "backups", "off": off}


def _run(sb: dict, *args: str, **extra: str) -> subprocess.CompletedProcess:
    env = {**sb["env"], **extra}
    return subprocess.run(["bash", str(BACKUP), *args], capture_output=True, text=True, env=env)


def _mode(p: Path) -> int:
    return stat.S_IMODE(p.stat().st_mode)


def test_backup_dry_run_writes_nothing(sandbox: dict) -> None:
    r = _run(sandbox)
    assert r.returncode == 0, r.stderr
    assert not sandbox["dir"].exists()


def test_backup_requires_offhost_target(sandbox: dict) -> None:
    r = _run(sandbox, "--apply", ERP_V2_BACKUP_OFFHOST_TARGET="")
    assert r.returncode != 0 and "no default" in r.stderr
    assert not sandbox["dir"].exists()


def test_backup_refuses_v1_backup_remote(sandbox: dict) -> None:
    r = _run(
        sandbox,
        "--apply",
        ERP_V2_BACKUP_OFFHOST_METHOD="rclone",
        ERP_V2_BACKUP_OFFHOST_TARGET="Backup:erp",
    )
    assert r.returncode != 0 and "Backup:" in r.stderr


def test_backup_apply_success_marker_and_modes(sandbox: dict) -> None:
    r = _run(sandbox, "--apply")
    assert r.returncode == 0, r.stderr
    d = sandbox["dir"]
    marker = d / "last-success"
    assert _mode(marker) == 0o600
    data = json.loads(marker.read_text())
    dump = d / data["artefact"]
    assert _mode(dump) == 0o600
    assert len(data["sha256"]) == 64 and data["offhost_verified"] is True
    assert (sandbox["off"] / data["artefact"]).read_bytes() == dump.read_bytes()
    for f in d.glob("erp_v2-*"):
        assert _mode(f) == 0o600
    assert not (d / "last-failure").exists()
    assert "PASSWORD" not in (d / data["roles_artefact"]).read_text()


@pytest.mark.parametrize(
    "extra, step",
    [
        ({"FAIL_DUMP": "1"}, "dump"),
        ({"FAIL_RESTORE": "1"}, "read-through"),
        ({"LEAK_HASH": "1"}, "roles"),
    ],
)
def test_backup_failure_leaves_last_success_untouched(sandbox: dict, extra: dict, step: str) -> None:
    assert _run(sandbox, "--apply").returncode == 0
    before = (sandbox["dir"] / "last-success").read_text()
    import time

    time.sleep(1.1)  # distinct artefact timestamps
    r = _run(sandbox, "--apply", **extra)
    assert r.returncode != 0
    assert (sandbox["dir"] / "last-success").read_text() == before
    failure = json.loads((sandbox["dir"] / "last-failure").read_text())
    assert failure["failed_step"] == step
    assert _mode(sandbox["dir"] / "last-failure") == 0o600
    assert not list(sandbox["dir"].glob("*.partial"))


def test_backup_prunes_only_its_own_files(sandbox: dict) -> None:
    import time

    d = sandbox["dir"]
    assert _run(sandbox, "--apply").returncode == 0
    foreign = d / "dotmac_erp-2020.dump"
    foreign.write_text("v1 file")
    for _ in range(2):
        time.sleep(1.1)
        assert _run(sandbox, "--apply", ERP_V2_BACKUP_KEEP="2").returncode == 0
    assert len(list(d.glob("erp_v2-2*.dump"))) == 2
    assert foreign.exists()
    assert len(list(sandbox["off"].glob("erp_v2-2*.dump"))) == 3  # off-host untouched


def test_backup_detects_offhost_corruption(sandbox: dict, tmp_path: Path) -> None:
    # A "copy" that corrupts the artefact must be caught by the fetch-back.
    bindir = tmp_path / "bin"
    cp = bindir / "cp"
    cp.write_text('#!/bin/sh\n/bin/cp "$@" && case "$2" in *offhost*) printf x >> "$2";; esac\n')
    cp.chmod(0o755)
    r = _run(sandbox, "--apply")
    assert r.returncode != 0
    assert "mismatch" in r.stderr
    assert not (sandbox["dir"] / "last-success").exists()
