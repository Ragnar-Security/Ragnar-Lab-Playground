"""Every setting app/config.py reads from the environment must reach the
portal container through each Compose file.

Compose passes a container only the variables its `environment:` list
names. A setting the application reads but no Compose file passes is
silently ignored: the operator's .env value never arrives. Each entry must
also map a name to itself (`NAME=${NAME:-}`), so one setting cannot be fed
from another's variable.
"""

import json
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Iterable, List, Set

import pytest
import yaml

from tests.test_release_compose import DUMMY_ENV, REPO, _compose_available

CONFIG = REPO / 'app' / 'config.py'
COMPOSE_FILES = (
    'docker-compose.yml',
    'docker-compose.prod.yml',
    'docker-compose.local.example.yml',
)

# Settings other than KOTH_* that must also reach every Compose file.
REQUIRED_SETTINGS: List[str] = [
    'LAB_FIXED_HOSTS', 'ACCESS_NOTE_PROXMOX', 'ACCESS_NOTE_AWS', 'ACCESS_NOTE_GCP',
    'SUPPORT_CONTACT']

# The ten KOTH_* settings config.py reads today, with the value each takes
# when unset or empty, and a value that differs from it.
KOTH_SETTINGS = {
    'KOTH_DEFAULT_SCAN_INTERVAL_SEC': (12, '17', 17),
    'KOTH_DEFAULT_CLAIM_COOLDOWN_SEC': (30, '45', 45),
    'KOTH_DEFAULT_BOX_OWNERSHIP_SCORE': (1.0, '2.5', 2.5),
    'KOTH_DEFAULT_PORT_OPEN_SCORE': (3.0, '4.5', 4.5),
    'KOTH_DEFAULT_EXP_SCORING': (True, 'false', False),
    'KOTH_DEFAULT_EXP_VAL': (60, '75', 75),
    'KOTH_DEFAULT_CLAIM_MODE': ('both', 'file', 'file'),
    'KOTH_DEFAULT_CLAIM_PORT': (31337, '4242', 4242),
    'KOTH_SNAPSHOT_INTERVAL_SEC': (60, '90', 90),
    'KOTH_STREAM_REVALIDATE_SEC': (60.0, '90', 90.0),
}

# A KOTH_* name that is the first string argument of a call that reads the
# environment: one of the _env_* helpers in config.py, os.environ.get or
# os.getenv. KOTH_CLAIM_MODES and KOTH_TEAM_COLORS are constants, not
# settings, and are never passed to such a call.
_KOTH_READ = re.compile(
    r"""(?:_env_\w+|os\.environ\.get|os\.getenv)\(\s*['"](KOTH_[A-Z0-9_]+)['"]""")


def koth_names_read_in(config_text: str) -> Set[str]:
    return set(_KOTH_READ.findall(config_text))


def koth_settings_read_by_config() -> Set[str]:
    return koth_names_read_in(CONFIG.read_text(encoding='utf-8'))


def _required_names() -> Set[str]:
    return koth_settings_read_by_config() | set(REQUIRED_SETTINGS)


def mapping_errors(compose_text: str, names: Iterable[str]) -> List[str]:
    """Name every setting whose vm-automation environment entry is missing
    or is not exactly `NAME=${NAME:-}`."""
    data = yaml.safe_load(compose_text)
    environment = data['services']['vm-automation']['environment']
    if isinstance(environment, dict):
        entries = {name: value for name, value in environment.items()}
    else:
        entries = {}
        for entry in environment:
            name, _, value = entry.partition('=')
            entries[name] = value
    errors = []
    for name in sorted(names):
        if name not in entries:
            errors.append(f'{name}: missing')
        elif entries[name] != '${' + name + ':-}':
            errors.append(f'{name}: maps to {entries[name]!r}, not ${{{name}:-}}')
    return errors


def test_compose_files_pass_lab_fixed_hosts():
    assert "_env_text('LAB_FIXED_HOSTS'" in CONFIG.read_text(encoding='utf-8')
    for compose_file in COMPOSE_FILES:
        text = (REPO / compose_file).read_text(encoding='utf-8')
        assert mapping_errors(text, ['LAB_FIXED_HOSTS']) == [], compose_file
    assert 'LAB_FIXED_HOSTS=' in (REPO / '.env.example').read_text(encoding='utf-8')


def test_config_reads_at_least_the_known_koth_names():
    # An empty or broken regex would make every check below pass vacuously.
    assert set(KOTH_SETTINGS) <= koth_settings_read_by_config()
    assert 'KOTH_CLAIM_MODES' not in koth_settings_read_by_config()
    assert 'KOTH_TEAM_COLORS' not in koth_settings_read_by_config()


@pytest.mark.parametrize('compose_file', COMPOSE_FILES)
def test_every_koth_setting_maps_to_itself_in_each_compose_file(compose_file):
    text = (REPO / compose_file).read_text(encoding='utf-8')
    assert mapping_errors(text, _required_names()) == []


def test_inventory_finds_digit_names_read_through_any_helper():
    text = ("KOTH_A = _env_bool('KOTH_V2_FLAG', True)\n"
            "KOTH_B = _env_text(\"KOTH_NAME\")\n"
            "KOTH_C = _env_optional_int('KOTH_LIMIT_3')\n"
            "KOTH_MODES = ('file', 'beacon')\n"
            "KOTH_D = other('KOTH_NOT_READ')\n")
    assert koth_names_read_in(text) == {'KOTH_V2_FLAG', 'KOTH_NAME', 'KOTH_LIMIT_3'}


def test_mapping_check_catches_crossed_and_missing_entries():
    text = (REPO / 'docker-compose.prod.yml').read_text(encoding='utf-8')
    assert mapping_errors(text, _required_names()) == []

    crossed = ('KOTH_DEFAULT_EXP_VAL=${KOTH_DEFAULT_EXP_VAL:-}',
               'KOTH_DEFAULT_EXP_VAL=${KOTH_DEFAULT_EXP_SCORING:-}')
    removed = '      - KOTH_DEFAULT_CLAIM_PORT=${KOTH_DEFAULT_CLAIM_PORT:-}\n'
    assert crossed[0] in text and removed in text
    broken = text.replace(*crossed).replace(removed, '')

    errors = mapping_errors(broken, _required_names())
    assert len(errors) == 2
    assert any(e.startswith('KOTH_DEFAULT_EXP_VAL: maps to') for e in errors)
    assert 'KOTH_DEFAULT_CLAIM_PORT: missing' in errors


# What docker needs to find its CLI plugins and daemon config. Nothing else
# is passed, so a variable such as LAB_PLAYGROUND_VERSION in the caller's
# shell cannot override the env file. The Windows names are absent on Linux.
_DOCKER_ENV_KEYS = (
    'PATH', 'HOME', 'DOCKER_CONFIG', 'DOCKER_HOST',
    'USERPROFILE', 'SYSTEMROOT', 'PROGRAMFILES', 'PROGRAMDATA',
    'APPDATA', 'LOCALAPPDATA',
)

COMPOSE_COMBINATIONS = (
    ['docker-compose.yml'],
    ['docker-compose.prod.yml', 'docker-compose.release.yml'],
    ['docker-compose.yml', 'docker-compose.local.example.yml'],
)


@pytest.mark.skipif(not _compose_available(),
                    reason='docker compose not available')
@pytest.mark.parametrize('files', COMPOSE_COMBINATIONS,
                         ids=lambda files: '+'.join(files))
def test_resolved_values_in_real_compose_combinations(tmp_path, files):
    sentinels = {name: f'sentinel-{name}' for name in _required_names()}
    env = {**DUMMY_ENV, 'LAB_PLAYGROUND_VERSION': '1.0.0', **sentinels}
    env_file = tmp_path / 'sentinels.env'
    env_file.write_text(''.join(f'{k}={v}\n' for k, v in env.items()))
    clean_env = {key: os.environ[key] for key in _DOCKER_ENV_KEYS
                 if key in os.environ}
    args = ['docker', 'compose', '--project-directory', str(REPO),
            '--env-file', str(env_file)]
    for name in files:
        args += ['-f', str(REPO / name)]

    result = subprocess.run(args + ['config', '--format', 'json'],
                            capture_output=True, text=True, check=False,
                            env=clean_env)

    assert result.returncode == 0, result.stderr
    resolved = json.loads(result.stdout)['services']['vm-automation']['environment']
    assert {name: resolved.get(name) for name in sentinels} == sentinels


# What python needs to start, and nothing from the caller's shell. A KOTH_*
# variable or a developer's .env must not reach the import.
_PYTHON_ENV_KEYS = ('PATH', 'SYSTEMROOT', 'TEMP', 'TMP', 'HOME', 'USERPROFILE', 'LANG')


def _imported_value(name, env_value):
    """The value app.config holds for `name` after a fresh import, with the
    variable unset (env_value None) or set to env_value."""
    env = {key: os.environ[key] for key in _PYTHON_ENV_KEYS if key in os.environ}
    env['FLASK_ENV'] = 'development'
    # config.py calls load_dotenv(); without this a developer's .env in the
    # repo root would re-add the variable the case leaves unset or empty.
    env['PYTHON_DOTENV_DISABLED'] = '1'
    if env_value is not None:
        env[name] = env_value
    code = (f'import json, sys, app.config; '
            f"print(json.dumps(sys.modules['app.config'].{name}))")
    result = subprocess.run([sys.executable, '-X', 'utf8', '-c', code], cwd=REPO, env=env,
                            capture_output=True, encoding='utf-8', check=False)
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout.strip().splitlines()[-1])


@pytest.mark.parametrize('name', sorted(KOTH_SETTINGS))
def test_fresh_import_unset_empty_and_set(name):
    default, raw, expected = KOTH_SETTINGS[name]

    assert _imported_value(name, None) == default
    assert _imported_value(name, '') == default
    assert _imported_value(name, raw) == expected
