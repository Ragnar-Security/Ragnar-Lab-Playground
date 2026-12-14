"""No shipped Compose file may put a secret on a process command line.

A container's processes appear in the host's process table, so any local
user can read a password from a healthcheck's or command's arguments. A
secret has to reach a process through its environment instead.
"""

import json
import os
import re
import shlex
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

from tests.test_release_compose import DUMMY_ENV, REPO, _compose_available

COMPOSE_FILES = sorted(REPO.glob('docker-compose*.yml'))
SECRET_REFERENCE = re.compile(
    r'\$\{?[A-Za-z0-9_]*(?:PASSWORD|PASSWD|PWD|SECRET|TOKEN)', re.IGNORECASE)
ASSIGNMENT = re.compile(r'[A-Za-z_][A-Za-z0-9_]*=')
SEPARATORS = {';', '&&', '||', '|'}


class _ComposeLoader(yaml.SafeLoader):
    """Reads Compose's merge tags (`!reset`, `!override`) as plain values."""


def _untagged(loader, _suffix, node):
    if isinstance(node, yaml.MappingNode):
        return loader.construct_mapping(node)
    if isinstance(node, yaml.SequenceNode):
        return loader.construct_sequence(node)
    return loader.construct_scalar(node)


_ComposeLoader.add_multi_constructor('!', _untagged)


def _services(path):
    document = yaml.load(path.read_text(encoding='utf-8'), Loader=_ComposeLoader)
    return (document or {}).get('services') or {}


def _process_entries(service):
    """Every value Compose turns into a process: healthcheck, command, entrypoint."""
    test = (service.get('healthcheck') or {}).get('test')
    for entry in (test, service.get('command'), service.get('entrypoint')):
        if entry:
            yield entry


def _argument_words(entry):
    """The words of `entry` that end up in some process's argument list.

    Compose replaces `$$` with `$`; a CMD-SHELL string then goes to a shell,
    which expands variables. Assignments in front of a command set that
    command's environment, so they are not arguments.
    """
    if isinstance(entry, str):
        words = shlex.split(entry.replace('$$', '$'))
    elif entry[0] == 'CMD-SHELL':
        words = shlex.split(' '.join(entry[1:]).replace('$$', '$'))
    elif entry[0] in ('CMD', 'NONE'):
        words = list(entry[1:])
    else:
        words = list(entry)
    arguments = []
    command_start = True
    for word in words:
        if command_start and ASSIGNMENT.match(word):
            continue
        command_start = word in SEPARATORS
        arguments.append(word)
    return arguments


def test_every_shipped_compose_file_is_checked():
    names = {path.name for path in COMPOSE_FILES}
    assert {'docker-compose.yml', 'docker-compose.prod.yml'} <= names


@pytest.mark.parametrize('path', COMPOSE_FILES, ids=lambda path: path.name)
def test_no_secret_variable_reaches_a_process_argument(path):
    leaks = []
    for name, service in _services(path).items():
        for entry in _process_entries(service):
            for word in _argument_words(entry):
                if SECRET_REFERENCE.search(word):
                    leaks.append(f'{name}: {word}')
    assert leaks == []


def _production_db_healthcheck():
    test = _services(REPO / 'docker-compose.prod.yml')['db']['healthcheck']['test']
    assert test[0] == 'CMD-SHELL'
    return ' '.join(test[1:]).replace('$$', '$')


@pytest.mark.skipif(shutil.which('sh') is None or os.name == 'nt',
                    reason='needs a POSIX shell')
def test_production_db_healthcheck_passes_the_root_password_by_environment(tmp_path):
    bin_dir = tmp_path / 'bin'
    bin_dir.mkdir()
    seen = tmp_path / 'seen'
    stub = bin_dir / 'mysqladmin'
    stub.write_text(
        '#!/bin/sh\n'
        f'printf "%s\\n" "$@" > "{seen}.argv"\n'
        f'printf "%s" "$MYSQL_PWD" > "{seen}.pwd"\n')
    stub.chmod(0o755)
    password = 'root pw $with #odd "chars"'

    result = subprocess.run(
        ['sh', '-c', _production_db_healthcheck()],
        env={'PATH': f'{bin_dir}:{os.environ["PATH"]}', 'MYSQL_ROOT_PASSWORD': password},
        capture_output=True, text=True, check=False)

    assert result.returncode == 0, result.stderr
    arguments = Path(f'{seen}.argv').read_text().splitlines()
    assert arguments[0] == 'ping'
    assert not any(password in argument for argument in arguments)
    assert Path(f'{seen}.pwd').read_text() == password


@pytest.mark.skipif(not _compose_available(), reason='docker compose not available')
@pytest.mark.parametrize('files', [
    ['docker-compose.prod.yml'],
    ['docker-compose.prod.yml', 'docker-compose.release.yml'],
], ids=['prod', 'release'])
def test_rendered_production_processes_carry_no_secret_value(tmp_path, files):
    env_file = tmp_path / 'dummy.env'
    env_file.write_text(''.join(f'{key}={value}\n' for key, value in
                                {**DUMMY_ENV, 'LAB_PLAYGROUND_VERSION': '1.0.0'}.items()))
    clean_env = {key: os.environ[key] for key in
                 ('PATH', 'HOME', 'DOCKER_CONFIG', 'DOCKER_HOST',
                  'SYSTEMROOT', 'USERPROFILE', 'APPDATA', 'LOCALAPPDATA', 'PROGRAMDATA')
                 if key in os.environ}
    args = ['docker', 'compose', '--project-directory', str(REPO),
            '--env-file', str(env_file)]
    for name in files:
        args += ['-f', str(REPO / name)]
    result = subprocess.run(args + ['config', '--format', 'json'], capture_output=True,
                            text=True, check=False, env=clean_env)
    assert result.returncode == 0, result.stderr

    secrets = [DUMMY_ENV['MYSQL_ROOT_PASSWORD'], DUMMY_ENV['MYSQL_PASSWORD']]
    for name, service in json.loads(result.stdout)['services'].items():
        rendered = json.dumps([service.get('healthcheck'), service.get('command'),
                               service.get('entrypoint')])
        for secret in secrets:
            assert secret not in rendered, name
