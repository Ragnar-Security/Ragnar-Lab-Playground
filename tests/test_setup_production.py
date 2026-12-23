"""setup-production.sh as an operator runs it: answers on stdin, docker and
proxmoxer replaced by stubs, and the resulting .env read the way Compose
reads it."""

import importlib.util
import json
import os
import shutil
import stat
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / 'setup-production.sh'
SECRET = '3f2b8c1e-7a4d-4e6f-9b0a-5c8d2e1f4a7b'

pytestmark = pytest.mark.skipif(sys.platform == 'win32' or shutil.which('bash') is None,
                                reason='runs the bash script with POSIX file modes')


def _preflight():
    spec = importlib.util.spec_from_file_location(
        '_setup_test_preflight', ROOT / 'scripts' / 'preflight_env.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def parse_env(path):
    return _preflight().parse_env(path.read_text(encoding='utf-8'))


@pytest.fixture
def site(tmp_path):
    """A deployment directory holding the shipped .env.example, plus stubs
    for docker, hostname and proxmoxer that record what they were given."""
    workdir = tmp_path / 'site'
    workdir.mkdir()
    shutil.copy(ROOT / '.env.example', workdir / '.env.example')

    bin_dir = tmp_path / 'bin'
    bin_dir.mkdir()
    for name, body in (('docker', 'echo "stub 0.0"'), ('hostname', 'echo 192.0.2.10')):
        stub = bin_dir / name
        stub.write_text(f'#!/bin/sh\n{body}\n')
        stub.chmod(0o755)

    py_dir = tmp_path / 'py'
    py_dir.mkdir()
    seen = tmp_path / 'proxmox.json'
    (py_dir / 'proxmoxer.py').write_text(
        'import json, os\n'
        'class _Version:\n'
        '    def get(self):\n'
        '        return {"version": "8.0"}\n'
        'class ProxmoxAPI:\n'
        '    def __init__(self, host, **kwargs):\n'
        f'        open({str(seen)!r}, "w").write(json.dumps({{"host": host, **kwargs}}))\n'
        '        if os.environ.get("STUB_FAIL"):\n'
        '            raise RuntimeError("rejected " + repr(kwargs))\n'
        '        self.version = _Version()\n')

    def run(answers, **env):
        result = subprocess.run(
            ['bash', str(SCRIPT)], input=answers, cwd=workdir, capture_output=True,
            text=True, check=False,
            env={**os.environ, 'PATH': f'{bin_dir}{os.pathsep}{os.environ["PATH"]}',
                 'PYTHONPATH': str(py_dir), **env})
        result.seen = json.loads(seen.read_text()) if seen.exists() else None
        return result

    run.dir = workdir
    run.env = workdir / '.env'
    return run


def _leftovers(workdir):
    return sorted(path.name for path in workdir.iterdir()
                  if path.name.startswith('.env.') and path.name != '.env.example')


def test_a_fresh_setup_with_a_token_writes_one_owner_only_env(site):
    result = site(f'pve.example.test\nsvc@pve\nportal\n{SECRET}\n')

    assert result.returncode == 0, result.stdout + result.stderr
    assert stat.S_IMODE(site.env.stat().st_mode) == 0o600
    assert _leftovers(site.dir) == []
    values = parse_env(site.env)
    assert values['PROXMOX_HOST'] == 'pve.example.test'
    assert values['PROXMOX_USER'] == 'svc@pve'
    assert values['PROXMOX_TOKEN_ID'] == 'portal'
    assert values['PROXMOX_TOKEN_SECRET'] == SECRET
    assert values['PROXMOX_PASSWORD'] == ''
    assert len(values['SECRET_KEY']) == 64
    assert len(values['MYSQL_ROOT_PASSWORD']) >= 32
    assert len(values['MYSQL_PASSWORD']) >= 24
    # ADMIN_PASSWORD and the site settings are the operator's to fill in.
    assert [line for line in _preflight().problems(values)
            if line.startswith(('SECRET_KEY', 'MYSQL', 'PROXMOX'))] == []
    assert result.seen['token_name'] == 'portal'
    assert result.seen['token_value'] == SECRET
    assert result.seen['user'] == 'svc@pve'
    assert 'password' not in result.seen
    assert 'WARNING' not in result.stdout
    assert SECRET not in result.stdout + result.stderr


ODD_PASSWORDS = [
    'pa$word #1',
    "it's \"quoted\"",
    '  spaced  out  ',
    '${HOME}x$(id)`id`',
    "a'b\"c$d#e f",
]


@pytest.mark.parametrize('password', ODD_PASSWORDS)
def test_a_password_is_a_warned_fallback_and_is_stored_literally(site, tmp_path, password):
    user = 'o\'brien"); open("pwned", "w") #@pam'

    result = site(f'pve.example.test\n{user}\n\n{password}\n')

    assert result.returncode == 0, result.stdout + result.stderr
    assert 'WARNING' in result.stdout and 'API token' in result.stdout
    values = parse_env(site.env)
    assert values['PROXMOX_PASSWORD'] == password
    assert values['PROXMOX_USER'] == user
    assert values['PROXMOX_TOKEN_ID'] == '' and values['PROXMOX_TOKEN_SECRET'] == ''
    assert result.seen['password'] == password
    assert result.seen['user'] == user
    assert not (site.dir / 'pwned').exists()
    assert password.strip() not in result.stdout + result.stderr


def _compose_available():
    if shutil.which('docker') is None:
        return False
    return subprocess.run(['docker', 'compose', 'version'], capture_output=True,
                          check=False).returncode == 0


@pytest.mark.skipif(not _compose_available(), reason='docker compose not available')
def test_compose_reads_the_written_values_literally(site, tmp_path):
    password = ODD_PASSWORDS[-1] + ' ' + ODD_PASSWORDS[3]
    result = site(f'pve.example.test\nroot@pam\n\n{password}\n')
    assert result.returncode == 0, result.stdout + result.stderr
    compose = tmp_path / 'compose.yml'
    compose.write_text(
        'services:\n'
        '  probe:\n'
        '    image: scratch\n'
        '    environment:\n'
        '      PROXMOX_PASSWORD: ${PROXMOX_PASSWORD}\n'
        '      SECRET_KEY: ${SECRET_KEY}\n'
        '      MYSQL_ROOT_PASSWORD: ${MYSQL_ROOT_PASSWORD}\n')
    clean_env = {key: os.environ[key] for key in ('PATH', 'HOME', 'DOCKER_CONFIG', 'DOCKER_HOST')
                 if key in os.environ}

    rendered = subprocess.run(
        ['docker', 'compose', '--project-directory', str(tmp_path), '--env-file',
         str(site.env), '-f', str(compose), 'config', '--format', 'json'],
        capture_output=True, text=True, check=False, env=clean_env)

    assert rendered.returncode == 0, rendered.stderr
    # `config` prints a Compose file, so it writes each literal $ as $$.
    environment = {key: value.replace('$$', '$') for key, value in
                   json.loads(rendered.stdout)['services']['probe']['environment'].items()}
    values = parse_env(site.env)
    assert environment['PROXMOX_PASSWORD'] == password
    assert environment['SECRET_KEY'] == values['SECRET_KEY']
    assert environment['MYSQL_ROOT_PASSWORD'] == values['MYSQL_ROOT_PASSWORD']


EXISTING = (
    '# operator settings\n'
    'SECRET_KEY=keep-this-signing-key-0123456789abcdef0123456789\n'
    'MYSQL_ROOT_PASSWORD="root pw that is live"\n'
    'MYSQL_PASSWORD=app-pw-that-is-live\n'
    'PROXMOX_HOST=pve.example.test\n'
    'PROXMOX_USER=svc@pve\n'
    "PROXMOX_PASSWORD='a b#c'\n"
    'PROXMOX_TOKEN_ID=\n'
    'PROXMOX_TOKEN_SECRET=\n'
)


def test_setup_advertises_the_configured_https_site(site, monkeypatch):
    monkeypatch.delenv('SITE_DOMAIN', raising=False)
    site.env.write_text(EXISTING + "SITE_DOMAIN=workbench.example.test\n")
    result = site('n\n')

    assert result.returncode == 0, result.stdout + result.stderr
    assert 'https://workbench.example.test' in result.stdout
    assert ':5000' not in result.stdout


def test_fresh_setup_does_not_advertise_the_example_domain(site, monkeypatch):
    monkeypatch.delenv('SITE_DOMAIN', raising=False)
    result = site(f'pve.example.test\nsvc@pve\nportal\n{SECRET}\n')

    assert result.returncode == 0, result.stdout + result.stderr
    assert 'https://lab.example.edu' not in result.stdout
    assert 'Set SITE_DOMAIN in .env' in result.stdout


def test_overwriting_env_keeps_the_site_domain(site, monkeypatch):
    monkeypatch.delenv('SITE_DOMAIN', raising=False)
    site.env.write_text(EXISTING + 'SITE_DOMAIN=workbench.example.test\n')

    result = site(f'y\npve.other.test\nsvc@pve\nportal\n{SECRET}\n')

    assert result.returncode == 0, result.stdout + result.stderr
    assert parse_env(site.env)['SITE_DOMAIN'] == 'workbench.example.test'
    assert 'https://workbench.example.test' in result.stdout


def test_overwriting_env_keeps_an_owner_only_copy_of_the_exact_previous_file(site):
    original = EXISTING.replace('\n', '\r\n').encode()
    site.env.write_bytes(original)
    site.env.chmod(0o644)

    result = site(f'y\npve.other.test\nsvc@pve\nportal\n{SECRET}\n')

    assert result.returncode == 0, result.stdout + result.stderr
    assert parse_env(site.env)['PROXMOX_HOST'] == 'pve.other.test'
    [name] = _leftovers(site.dir)
    backup = site.dir / name
    assert backup.read_bytes() == original
    assert stat.S_IMODE(backup.stat().st_mode) == 0o600
    assert name in result.stdout
    assert 'root pw that is live' not in result.stdout + result.stderr


def test_keeping_an_existing_env_changes_no_value(site):
    site.env.write_text(EXISTING)

    result = site('n\npve.other.test\nroot@pam\n\nnew-password\n')

    assert result.returncode == 0, result.stdout + result.stderr
    assert site.env.read_text() == EXISTING
    assert 'Proxmox Configuration' not in result.stdout
    assert _leftovers(site.dir) == []
    # The connection test uses the file as written, quoted value included.
    assert result.seen['password'] == 'a b#c'
    assert result.seen['host'] == 'pve.example.test'


def test_keeping_an_existing_env_fills_only_absent_or_empty_secrets(site):
    site.env.write_text(EXISTING.replace('MYSQL_ROOT_PASSWORD="root pw that is live"\n',
                                         'MYSQL_ROOT_PASSWORD=\n')
                        .replace('MYSQL_PASSWORD=app-pw-that-is-live\n', ''))

    result = site('n\n')

    assert result.returncode == 0, result.stdout + result.stderr
    values = parse_env(site.env)
    assert values['SECRET_KEY'] == 'keep-this-signing-key-0123456789abcdef0123456789'
    assert values['PROXMOX_PASSWORD'] == 'a b#c'
    assert len(values['MYSQL_ROOT_PASSWORD']) >= 32
    assert len(values['MYSQL_PASSWORD']) >= 24
    kept = [line for line in EXISTING.splitlines() if not line.startswith('MYSQL_')]
    assert [line for line in site.env.read_text().splitlines()
            if not line.startswith('MYSQL_')] == kept
    assert stat.S_IMODE(site.env.stat().st_mode) == 0o600


def test_an_interrupted_fresh_setup_writes_no_env(site):
    result = site('pve.example.test\n')

    assert result.returncode != 0
    assert not site.env.exists()
    assert _leftovers(site.dir) == []


def test_an_interrupted_overwrite_leaves_the_existing_env_alone(site):
    site.env.write_text(EXISTING)

    result = site('y\npve.example.test\nroot@pam\n')

    assert result.returncode != 0
    assert site.env.read_text() == EXISTING
    assert _leftovers(site.dir) == []


@pytest.mark.parametrize('answers, key, value', [
    ('pve.example.test\nroot@pam\n\nback\\slash\n', 'PROXMOX_PASSWORD', 'back\\slash'),
    (f'pve.example.test\nsvc@pve\nportal\nnot-a-uuid-{SECRET[:8]}\n',
     'PROXMOX_TOKEN_SECRET', f'not-a-uuid-{SECRET[:8]}'),
    (f'pve.example.test\nsvc@pve\nsvc@pve!portal\n{SECRET}\n', 'PROXMOX_TOKEN_ID', None),
    ('pve.example.test\nroot@pam\n\n\n', 'PROXMOX_PASSWORD', None),
    ('\nroot@pam\n\nsome-password\n', 'PROXMOX_HOST', None),
])
def test_an_answer_that_cannot_be_used_is_refused_before_writing(site, answers, key, value):
    result = site(answers)

    assert result.returncode != 0
    assert key in result.stderr
    if value:
        assert value not in result.stdout + result.stderr
    assert not site.env.exists()
    assert _leftovers(site.dir) == []


def test_a_failed_connection_test_prints_no_credential(site):
    result = site(f'pve.example.test\nsvc@pve\nportal\n{SECRET}\n', STUB_FAIL='1')

    assert result.returncode == 0, result.stdout + result.stderr
    assert 'Failed to connect to Proxmox' in result.stdout
    assert SECRET not in result.stdout + result.stderr


MULTILINE_INSTRUCTIONS = (
    "VPN_INSTRUCTIONS='Connect to the VPN first.\n"
    "MYSQL_PASSWORD=\n"
    "SECRET_KEY=\n"
    "Then sign in.'\n"
)


# Catches keep mode reading a line inside a multi-line value as an empty
# secret and rotating the live one it then finds.
def test_keeping_an_env_with_assignment_text_in_a_multiline_value_changes_nothing(site):
    original = EXISTING + MULTILINE_INSTRUCTIONS
    site.env.write_text(original)

    result = site('n\n')

    assert result.returncode == 0, result.stdout + result.stderr
    assert site.env.read_text() == original
    assert 'nothing was changed' in result.stdout
    assert parse_env(site.env)['MYSQL_PASSWORD'] == 'app-pw-that-is-live'


def test_keep_fills_an_empty_secret_and_leaves_a_multiline_value_intact(site):
    original = (EXISTING.replace('MYSQL_PASSWORD=app-pw-that-is-live\n', 'MYSQL_PASSWORD=\n')
                + MULTILINE_INSTRUCTIONS)
    site.env.write_text(original)

    result = site('n\n')

    assert result.returncode == 0, result.stdout + result.stderr
    values = parse_env(site.env)
    assert len(values['MYSQL_PASSWORD']) >= 24
    assert values['VPN_INSTRUCTIONS'] == ('Connect to the VPN first.\nMYSQL_PASSWORD=\n'
                                          'SECRET_KEY=\nThen sign in.')
    assert site.env.read_text().endswith(MULTILINE_INSTRUCTIONS)
    assert values['SECRET_KEY'] == 'keep-this-signing-key-0123456789abcdef0123456789'


def test_a_token_owner_proxmox_accepts_is_accepted(site):
    result = site(f'pve.example.test\nsvc!ops@pve\nportal\n{SECRET}\n')

    assert result.returncode == 0, result.stdout + result.stderr
    assert parse_env(site.env)['PROXMOX_USER'] == 'svc!ops@pve'
    assert result.seen['user'] == 'svc!ops@pve'
