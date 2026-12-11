"""app/catalog/catalog-v2.schema.json, the JSON Schema editors and CI use.

The fixtures here are written independently of the loader: each states one
property of the format the schema must accept or refuse.
"""

import json
from pathlib import Path

import pytest
import yaml
from jsonschema import Draft202012Validator

from app.catalog.source import StrictLoader


REPO = Path(__file__).resolve().parent.parent
SCHEMA = json.loads((REPO / 'app' / 'catalog' / 'catalog-v2.schema.json').read_text(encoding='utf-8'))
VALIDATOR = Draft202012Validator(SCHEMA)

VALID = {
    'minimal root': 'catalog_version: 2\n',
    'full root': """\
catalog_version: 2
nodes:
  node1:
    storage: local-zfs
defaults:
  uptime_minutes: 240
  extend_time_minutes: null
  load_balancing:
    enabled: true
  backend: proxmox
profiles:
  base:
    type: qemu
    cores: 2
  child:
    extends: [base]
    memory: null
group_profiles:
  timed:
    available:
      from: "2027-02-01T08:00:00-05:00"
include:
  - catalog.d/*.yaml
deployment_groups:
  - display_name: Lab
    extends: timed
    enabled: true
    templates:
      - name: box
        extends: child
        image: base-image
""",
    'images fragment': """\
images:
  base-image:
    proxmox:
      node1:
        vmid: 9100
        name: base-image-0000000-202701010000
      node2: 9200
    aws:
      image_id: ami-00000000
    gcp:
      image: base-image
    azure:
      image: /images/base
""",
    'v1 machine keys pass through': """\
deployment_groups:
  - display_name: Lab
    group_mode: true
    koth_mode: false
    templates:
      - name: box
        type: lxc
        ostemplate: local:vztmpl/base.tar.zst
        entry_point: true
        static_mac: "02:00:00:00:00:01"
        koth_services: [ssh]
        some_future_key: {anything: [1, 2]}
        proxmox:
          template_locations:
            node1: 9100
        aws:
          image_id: ami-00000000
          instance_type: t3.small
""",
}

INVALID = {
    'version 1 root': 'catalog_version: 1\n',
    'boolean version': 'catalog_version: true\n',
    'defaults key outside the four': 'catalog_version: 2\ndefaults:\n  enabled: true\n',
    'fragment with nodes': 'nodes:\n  node1: {storage: local-zfs}\n',
    'fragment with include': 'include: ["x/*.yaml"]\n',
    'empty include': 'catalog_version: 2\ninclude: []\n',
    'memory not a number': 'profiles:\n  base:\n    memory: lots\n',
    'extends not a name': 'profiles:\n  base:\n    extends: 5\n',
    'unknown window key': ('deployment_groups:\n  - display_name: Lab\n'
                           '    available:\n      start: "2027-02-01T00:00:00Z"\n'),
    'VMID zero': 'images:\n  base:\n    proxmox:\n      node1: 0\n',
    'unknown image backend': 'images:\n  base:\n    proxmx:\n      node1: 9100\n',
    'misspelled group key': 'deployment_groups:\n  - display_name: Lab\n    enable: true\n',
    'group without a name': 'deployment_groups:\n  - enabled: true\n',
}


def _load(text):
    return yaml.load(text, Loader=StrictLoader)


def test_schema_valid_and_invalid_fixtures_root_fragment_passthrough():
    Draft202012Validator.check_schema(SCHEMA)
    for name, text in VALID.items():
        errors = [error.message for error in VALIDATOR.iter_errors(_load(text))]
        assert errors == [], (name, errors)
    for name, text in INVALID.items():
        assert not VALIDATOR.is_valid(_load(text)), name


@pytest.mark.parametrize('path', sorted(
    path for directory in (REPO / 'examples' / 'catalog-v2', REPO / 'tests' / 'fixtures' / 'catalog_v2')
    for path in directory.rglob('*.yaml') if path.name != 'expected-v1.yaml'), ids=lambda path: path.name)
def test_shipped_catalogs_match_the_schema(path):
    errors = [error.message for error in VALIDATOR.iter_errors(_load(path.read_text(encoding='utf-8')))]
    assert errors == []
