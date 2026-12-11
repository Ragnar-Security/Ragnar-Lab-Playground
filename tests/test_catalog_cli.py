"""`python -m app.catalog`: validate, render, schema, promote,
rollback-snapshot, explain and new-lab.

None of them may open a database or a provider connection, and render only
ever writes a file the portal accepts.
"""

import importlib
import json
import os
import shutil
import subprocess
import sys
from datetime import datetime
from pathlib import Path

import pytest
import yaml

from app.catalog.cli import PORTAL_DEFAULTS, main


REPO = Path(__file__).resolve().parent.parent
EXAMPLES = REPO / 'examples' / 'catalog-v2'
FIXTURE = REPO / 'tests' / 'fixtures' / 'catalog_v2'


@pytest.fixture(autouse=True)
def proxmox_only(monkeypatch):
    monkeypatch.setattr(importlib.import_module('app.config'), 'ENABLED_BACKENDS', ('proxmox',))


def _run(capsys, *args):
    code = main([str(arg) for arg in args])
    out, err = capsys.readouterr()
    return code, out, err


def _copy(source, tmp_path):
    root = tmp_path / 'catalog'
    shutil.copytree(source, root)
    return root


def _write(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding='utf-8')
    return path


def _tree(root):
    return {path.relative_to(root).as_posix(): path.read_bytes()
            for path in sorted(root.rglob('*')) if path.is_file()}


# --- render and validate -------------------------------------------------------------

def test_example_renders_to_its_expected_v1(capsys):
    code, out, err = _run(capsys, 'render', EXAMPLES)
    assert code == 0, err
    expected = yaml.safe_load((EXAMPLES / 'expected-v1.yaml').read_text(encoding='utf-8'))
    assert yaml.safe_load(out) == expected
    # The file argument and the directory name the same catalog.
    assert _run(capsys, 'render', EXAMPLES / 'templates.yaml')[1] == out
    code, out, err = _run(capsys, 'validate', EXAMPLES)
    assert code == 0, err
    assert 'ok' in out


def test_render_refuses_output_failing_v1_validation(capsys, tmp_path):
    root = _write(tmp_path / 'templates.yaml', """\
catalog_version: 2
deployment_groups:
  - display_name: Shared
    enabled: true
    group_mode: true
    templates:
      - name: box
        type: qemu
        template_locations:
          node1: 9100
""")
    out_file = tmp_path / 'rendered.yaml'
    code, out, err = _run(capsys, 'render', root, '--out', out_file)
    assert code == 1
    assert out == ''
    assert 'entry_point' in err
    assert not out_file.exists()
    assert _run(capsys, 'validate', root)[0] == 1

    code, out, err = _run(capsys, 'render', tmp_path / 'missing')
    assert code == 1 and 'Unable to load' in err


def test_render_writes_out_file_atomically(capsys, tmp_path):
    out_file = tmp_path / 'templates.yaml'
    code, out, err = _run(capsys, 'render', EXAMPLES, '--out', out_file)
    assert code == 0, err
    assert yaml.safe_load(out_file.read_text(encoding='utf-8')) == yaml.safe_load(
        (EXAMPLES / 'expected-v1.yaml').read_text(encoding='utf-8'))
    assert [path.name for path in tmp_path.iterdir()] == ['templates.yaml']


CHECK_ISOLATION = r"""
import json, socket, sys
def refuse(*args, **kwargs):
    raise AssertionError('network connection attempted')
socket.socket.connect = refuse
socket.create_connection = refuse
from app.catalog.cli import main
codes = [main(argv) for argv in json.loads(sys.argv[1])]
loaded = sorted(name for name in sys.modules
                if name.split('.')[0] in ('proxmoxer', 'boto3', 'google', 'pymysql', 'MySQLdb')
                or name in ('app.proxmox_service', 'app.routes'))
print(json.dumps({'codes': codes, 'loaded': loaded}))
"""


def test_cli_needs_no_database_or_proxmox(tmp_path):
    root = _copy(EXAMPLES, tmp_path)
    commands = [['validate', str(root)], ['render', str(root)], ['schema'],
                ['explain', str(root), 'Windows Lab'],
                ['rollback-snapshot', str(root), '--out', str(tmp_path / 'snapshot.yaml')],
                ['new-lab', str(root), 'Other Lab', '--image', 'linux-db', '--profile', 'linux-ssh']]
    env = {key: value for key, value in os.environ.items()
           if not key.startswith(('MYSQL', 'DATABASE', 'PROXMOX', 'AWS', 'GCP', 'GOOGLE'))}
    env.update(ENABLED_BACKENDS='proxmox', PROXMOX_HOST='192.0.2.1',
               DATABASE_URL='mysql+pymysql://user:secret@192.0.2.1/none',
               TEMPLATES_FILE=str(tmp_path / 'absent.yaml'), PYTHONPATH=str(REPO))
    result = subprocess.run([sys.executable, '-c', CHECK_ISOLATION, json.dumps(commands)],
                            capture_output=True, text=True, cwd=tmp_path, env=env, timeout=120)
    assert result.returncode == 0, result.stderr
    report = json.loads(result.stdout.strip().splitlines()[-1])
    assert report == {'codes': [0, 0, 0, 0, 0, 0], 'loaded': []}


# --- promote ---------------------------------------------------------------------------

PENDING = {'images': {'windows-workstation': {'proxmox': {
    'node1': {'vmid': 7111, 'name': 'windows-workstation-fed4321-202703010900'},
    'node2': {'vmid': 7211, 'name': 'windows-workstation-fed4321-202703010900'}}}}}


def test_promote_validates_and_renames_atomically(capsys, tmp_path, monkeypatch):
    root = _copy(EXAMPLES, tmp_path)
    pending_dir = tmp_path / 'pending'
    pending = _write(pending_dir / 'windows-workstation.json', json.dumps(PENDING))

    replaced = []
    real_replace = os.replace

    def recording(source, target):
        replaced.append((Path(source), Path(target)))
        return real_replace(source, target)
    monkeypatch.setattr(os, 'replace', recording)

    code, out, err = _run(capsys, 'promote', root, pending)
    assert code == 0, err
    target = root / 'images.d' / 'windows-workstation.yaml'
    assert yaml.safe_load(target.read_text(encoding='utf-8')) == PENDING
    [(source, destination)] = replaced
    assert destination == target and source.parent == target.parent
    assert sorted(path.name for path in target.parent.iterdir()) == ['linux.yaml', 'windows-workstation.yaml']
    rendered = yaml.safe_load(_run(capsys, 'render', root)[1])
    [machine] = next(group['templates'] for group in rendered['deployment_groups']
                     if group['display_name'] == 'Windows Lab')
    assert machine['template_locations'] == {'node1': 7111, 'node2': 7211}
    assert pending.exists()

    before = _tree(root)
    bad_entries = [
        {'images': {'windows-workstation': {'proxmox': {'node1': {'vmid': 0}}}}},
        {'images': {'windows-workstation': {'proxmox': {'node1': 7111}}},
         'deployment_groups': []},
        {'images': {'windows-workstation': {'proxmx': {'node1': 7111}}}},
        {'images': {'linux-db': {'proxmox': {'node1': 7300}}}},
    ]
    for entry in bad_entries:
        bad = _write(pending_dir / 'windows-workstation.json', json.dumps(entry))
        code, out, err = _run(capsys, 'promote', root, bad)
        assert code == 1, entry
        assert err
        assert _tree(root) == before
    assert 'linux-db' in err and 'images.d/linux.yaml' in err


# --- rollback-snapshot -------------------------------------------------------------------

def test_rollback_snapshot_removes_groups_whose_window_is_not_open(capsys, tmp_path, monkeypatch):
    root = _copy(EXAMPLES, tmp_path)
    windows = {'Opening Lab': {'from': '2027-03-01T00:00:00Z'},
               'Open Lab': {'from': '2027-01-01T00:00:00Z', 'until': '2027-03-01T00:00:00Z'},
               'Closed Lab': {'until': '2027-01-01T00:00:00Z'}}
    groups = [{'display_name': name, 'enabled': True, 'available': window,
               'templates': [{'name': 'box', 'extends': 'linux-ssh', 'image': 'linux-db'}]}
              for name, window in windows.items()]
    _write(root / 'catalog.d' / 'timed.yaml', yaml.safe_dump({'deployment_groups': groups}))
    monkeypatch.setattr('app.catalog.availability._now',
                        lambda: datetime.fromisoformat('2027-02-01T00:00:00+00:00'))

    snapshot = tmp_path / 'templates.v1-rollback.yaml'
    code, out, err = _run(capsys, 'rollback-snapshot', root, '--out', snapshot)
    assert code == 0, err
    assert 'Opening Lab' in err and 'Closed Lab' in err
    document = yaml.safe_load(snapshot.read_text(encoding='utf-8'))
    assert 'catalog_version' not in document
    assert [group['display_name'] for group in document['deployment_groups']] == [
        'Linux Pair Lab', 'Open Lab', 'Windows Lab']
    assert all('available' not in group for group in document['deployment_groups'])

    # The snapshot is an ordinary v1 file the portal loads as it is.
    monkeypatch.setattr('app.template_manager.TEMPLATES_FILE', str(snapshot))
    from app.template_manager import load_template_config, validate_template_config
    assert load_template_config() == document
    assert validate_template_config(document)[0] == []


# --- explain -----------------------------------------------------------------------------

def test_explain_names_the_source_of_every_value(capsys):
    code, out, err = _run(capsys, 'explain', FIXTURE, 'Desktop Lab')
    assert code == 0, err
    lines = out.splitlines()
    assert lines[0] == 'Desktop Lab  (catalog.d/desktop-lab.yaml)'
    expected = [
        '  description: "Workstation reached over remote desktop."  <- the lab (catalog.d/desktop-lab.yaml)',
        '  uptime_minutes: 240  <- defaults (templates.yaml)',
        '  extend_time_minutes: 120  <- defaults (templates.yaml)',
        '  load_balancing.cpu_threshold: 80.0  <- group profile balanced (templates.yaml)',
        '  machine workstation (profile base-qemu -> profile desktop -> machine workstation):',
        '    type: "qemu"  <- profile base-qemu (templates.yaml)',
        '    cores: 4  <- profile desktop (templates.yaml)',
        '    memory: 6144  <- profile desktop (templates.yaml)',
        '    full_clone: true  <- profile base-qemu (templates.yaml)',
        '    connect.protocol: "rdp"  <- profile desktop (templates.yaml)',
        '    entry_point: true  <- machine workstation (catalog.d/desktop-lab.yaml)',
        '    template_locations.node2: 9201  <- image workstation (images.d/registry.yaml)',
        '    template_names.node1: "workstation-0000000-202701010000"'
        '  <- image workstation (images.d/registry.yaml)',
        '    storage_locations.node1: "fast-pool"  <- nodes.node1.storage (templates.yaml)',
    ]
    for line in expected:
        assert line in lines, line
    # Every value line names where it came from.
    for line in lines[1:]:
        if not line.rstrip().endswith(':'):
            assert '  <- ' in line and line.split('  <- ', 1)[1].strip(), line

    code, out, err = _run(capsys, 'explain', FIXTURE, 'Server Lab')
    assert code == 0, err
    lines = out.splitlines()
    assert ('  extend_time_minutes: 1440  <- portal default '
            '(deleted with null by the lab (catalog.d/server-lab.yaml))') in lines
    assert ('    full_clone: true  <- portal default '
            '(deleted with null by machine server (catalog.d/server-lab.yaml))') in lines
    assert '    memory: 1024  <- machine server (catalog.d/server-lab.yaml)' in lines
    assert '    template_locations.node1: 9102  <- image server (images.d/registry.yaml)' in lines

    code, out, err = _run(capsys, 'explain', FIXTURE, 'Desktop Lb')
    assert code == 1
    assert "did you mean 'Desktop Lab'" in err


# Catches explain reporting a portal default the deploy path no longer uses.
def test_portal_defaults_match_the_deploy_path():
    pytest.importorskip('fcntl')
    from app.routes.vm_creation import extract_template_config
    machine = extract_template_config({})
    for key, value in PORTAL_DEFAULTS['machine'].items():
        assert machine[{'entry_point': 'is_entry_point'}.get(key, key)] == value, key
    assert PORTAL_DEFAULTS['group'] == {'uptime_minutes': 4320, 'extend_time_minutes': 1440}


# --- new-lab -----------------------------------------------------------------------------

def test_new_lab_writes_a_valid_fragment_and_never_overwrites(capsys, tmp_path):
    root = _copy(EXAMPLES, tmp_path)
    code, out, err = _run(capsys, 'new-lab', root, 'Web Lab', '--image', 'linux-web',
                          '--profile', 'linux-ssh')
    assert code == 0, err
    fragment = root / 'catalog.d' / 'web-lab.yaml'
    text = fragment.read_text(encoding='utf-8')
    body = [line for line in text.splitlines() if line.strip() and not line.lstrip().startswith('#')]
    # Block style: one key per line, no flow mappings or sequences.
    assert not any('{' in line or '[' in line for line in body), text
    for placeholder in ('# group_mode:', '# uptime_minutes:', '# available:', '# memory:'):
        assert placeholder in text
    rendered = yaml.safe_load(_run(capsys, 'render', root)[1])
    group = next(g for g in rendered['deployment_groups'] if g['display_name'] == 'Web Lab')
    assert group['enabled'] is True and 'group_mode' not in group
    [machine] = group['templates']
    assert machine['name'] == 'linux-web'
    assert machine['entry_point'] is True and machine['type'] == 'qemu'
    assert machine['template_locations'] == {'node1': 7105, 'node2': 7205}

    before = fragment.read_bytes()
    code, out, err = _run(capsys, 'new-lab', root, 'Web Lab', '--image', 'linux-db')
    assert code == 1 and 'exists' in err
    assert fragment.read_bytes() == before

    code, out, err = _run(capsys, 'new-lab', root, 'Team Lab', '--image', 'linux-web',
                          '--profile', 'group-entry', '--group-mode')
    assert code == 0, err
    rendered = yaml.safe_load(_run(capsys, 'render', root)[1])
    team = next(g for g in rendered['deployment_groups'] if g['display_name'] == 'Team Lab')
    assert team['group_mode'] is True and team['templates'][0]['entry_point'] is True

    files = _tree(root)
    code, out, err = _run(capsys, 'new-lab', root, 'Typo Lab', '--image', 'linux-wbe')
    assert code == 1 and "did you mean 'linux-web'" in err
    code, out, err = _run(capsys, 'new-lab', root, 'Typo Lab', '--image', 'linux-web',
                          '--profile', 'linux-sh')
    assert code == 1 and "did you mean 'linux-ssh'" in err
    assert _tree(root) == files


# --- errors ------------------------------------------------------------------------------

@pytest.mark.parametrize('fragment,expected', [
    ('deployment_groups:\n  - display_name: Lab\n    templates:\n      - name: box\n'
     '        extends: windows-rpd\n',
     ['catalog.d/typo.yaml, line 5', "unknown profile 'windows-rpd'", "did you mean 'windows-rdp'"]),
    ('deployment_groups:\n  - display_name: Lab\n    templates:\n      - name: box\n'
     '        image: linux-wbe\n',
     ['catalog.d/typo.yaml, line 5', "unknown image 'linux-wbe'", "did you mean 'linux-web'"]),
    ('nodes:\n  node1: {}\n',
     ['catalog.d/typo.yaml, line 1', "'nodes' is not allowed", 'root']),
    ('profile:\n  extra:\n    cores: 1\n',
     ['catalog.d/typo.yaml, line 1', "'profile' is not allowed", "did you mean 'profiles'"]),
])
def test_errors_name_file_line_and_closest_name(capsys, tmp_path, fragment, expected):
    root = _copy(EXAMPLES, tmp_path)
    _write(root / 'catalog.d' / 'typo.yaml', fragment)
    code, out, err = _run(capsys, 'validate', root)
    assert code == 1
    for text in expected:
        assert text in err, err


def test_unknown_default_and_group_key_name_the_closest_key(capsys, tmp_path):
    root = _copy(EXAMPLES, tmp_path)
    text = (root / 'templates.yaml').read_text(encoding='utf-8')
    (root / 'templates.yaml').write_text(text.replace('  uptime_minutes: 240', '  uptime_minute: 240'),
                                         encoding='utf-8')
    code, out, err = _run(capsys, 'validate', root)
    assert code == 1
    assert 'templates.yaml, line 21' in err
    assert "did you mean 'uptime_minutes'" in err

    root = _copy(EXAMPLES, tmp_path / 'second')
    _write(root / 'catalog.d' / 'typo.yaml',
           'deployment_groups:\n  - display_name: Lab\n    enable: true\n    templates: []\n')
    code, out, err = _run(capsys, 'validate', root)
    assert code == 0
    assert "unknown top-level key 'enable' (did you mean 'enabled'?)" in out + err
