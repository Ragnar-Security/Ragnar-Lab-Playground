"""Behavior tests for the authentication deployment helper."""

import stat
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "deploy_auth.sh"
COMPLETE_ENV = (
    "SECRET_KEY=test-only-secret\n"
    "ADMIN_LOGIN_ID=admin\n"
    "ADMIN_PASSWORD=Ad-7gFs2kL9pXv5MuC1q\n"
    "ADMIN_USERS=admin\n"
)


def _run(workdir, env=None):
    # umask 022, the common default, under which a new file is world-readable.
    return subprocess.run(
        ["bash", "-c", 'umask 022 && exec bash "$0"', str(SCRIPT)],
        cwd=workdir, capture_output=True, text=True, check=False, env=env)


def test_deploy_auth_requires_operator_admin_password(tmp_path):
    (tmp_path / ".env").write_text(
        "SECRET_KEY=test-only-secret\n"
        "ADMIN_LOGIN_ID=admin\n"
        "ADMIN_USERS=admin\n"
    )

    result = _run(tmp_path)

    assert result.returncode != 0
    assert "ADMIN_PASSWORD" in result.stdout
    assert "docker" not in result.stderr.lower()


posix_only = pytest.mark.skipif(sys.platform == "win32", reason="POSIX file modes")


@posix_only
def test_a_new_env_holding_the_generated_secret_key_is_owner_only(tmp_path):
    result = _run(tmp_path)

    env = tmp_path / ".env"
    assert result.returncode != 0
    assert "SECRET_KEY=" in env.read_text()
    assert stat.S_IMODE(env.stat().st_mode) == 0o600


@posix_only
def test_an_existing_readable_env_is_made_owner_only(tmp_path):
    env = tmp_path / ".env"
    env.write_text("ADMIN_LOGIN_ID=admin\n")
    env.chmod(0o644)

    _run(tmp_path)

    assert stat.S_IMODE(env.stat().st_mode) == 0o600


@posix_only
def test_the_roster_reaches_the_container_on_stdin_not_its_filesystem(tmp_path):
    (tmp_path / ".env").write_text(COMPLETE_ENV)
    roster = "SIS User ID,SIS Login ID\n100000001,alice\n"
    (tmp_path / "students.csv").write_text(roster)
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    calls = tmp_path / "docker.log"
    received = tmp_path / "stdin.csv"
    (bin_dir / "docker").write_text(
        "#!/bin/sh\n"
        f'echo "$*" >> "{calls}"\n'
        'case "$*" in\n'
        f'  *import_students.py*) cat > "{received}" ;;\n'
        "esac\n")
    (bin_dir / "sleep").write_text("#!/bin/sh\nexit 0\n")
    for stub in bin_dir.iterdir():
        stub.chmod(0o755)

    result = _run(tmp_path, env={"PATH": f"{bin_dir}:/usr/bin:/bin"})

    assert result.returncode == 0, result.stdout + result.stderr
    lines = calls.read_text().splitlines()
    assert not any(line.split()[0] == "cp" for line in lines)
    importing = [line for line in lines if "import_students.py" in line]
    assert len(importing) == 1
    assert importing[0].split()[:2] == ["exec", "-i"]
    assert importing[0].split()[-1] == "-"
    assert received.read_text() == roster
