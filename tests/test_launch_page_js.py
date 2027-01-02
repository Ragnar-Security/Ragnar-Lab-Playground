"""What the launch page and My Labs say about each machine.

The portal answers /templates and /list, and Node runs the real
static/js/vm-operations.js on those answers, so a wrong value on either side
shows up in the text a user reads.
"""

import html
import importlib
import json
import re
import shutil
import subprocess
from datetime import datetime, timedelta
from pathlib import Path

import pytest

from app.models import VMRecord, db
from tests.backends.fake_backend import registered_fake_backend
from tests.test_admin_only_groups import (  # noqa: F401  (portal is a fixture)
    catalog, machine, portal, staff_lab,
)

ROOT = Path(__file__).resolve().parent.parent
GCP = {'image': 'projects/example/global/images/lab', 'machine_type': 'e2-medium'}
AWS = {'image_id': 'ami-placeholder', 'instance_type': 't3.medium'}

HARNESS = r"""
const fs = require('fs');
const vm = require('vm');
const [utilsPath, opsPath, answersJson] = process.argv.slice(1);
const answers = JSON.parse(answersJson);

const elements = {};
function element(id) {
  if (!elements[id]) {
    elements[id] = { id, innerHTML: '', value: '', dataset: {}, style: {}, handlers: {},
                     appendChild() {}, querySelector() { return null; },
                     addEventListener(type, fn) { this.handlers[type] = fn; } };
  }
  return elements[id];
}

const context = {
  console: { log() {}, warn() {}, error: console.error },
  setTimeout() {}, setInterval() { return 0; }, clearInterval() {},
  navigator: {},
  document: {
    body: element('body'),
    createElement: () => ({}),
    getElementById: element,
    addEventListener() {},
    querySelectorAll: () => [],
  },
  fetch: (url) => Promise.resolve({ json: () => Promise.resolve(answers[url]) }),
};
context.window = context;
vm.createContext(context);
vm.runInContext(fs.readFileSync(utilsPath, 'utf8'), context);
vm.runInContext(fs.readFileSync(opsPath, 'utf8'), context);
vm.runInContext('loadDeploymentGroups(); loadVMList();', context);

setImmediate(() => setImmediate(() => {
  const select = element('deployment_group');
  const launch = {};
  for (const group of answers['/templates'].deployment_groups) {
    select.value = group.display_name;
    select.handlers.change.call(select);
    launch[group.display_name] = element('deployment-templates').innerHTML;
  }
  process.stdout.write(JSON.stringify({ launch, labs: element('my-labs-content').innerHTML }));
}));
"""


def _render(client):
    node = shutil.which('node')
    if node is None:
        pytest.skip('node is required to execute static/js')
    answers = {url: client.get(url).get_json() for url in ('/templates', '/list')}
    result = subprocess.run(
        [node, '-e', HARNESS, str(ROOT / 'static/js/utils.js'),
         str(ROOT / 'static/js/vm-operations.js'), json.dumps(answers)],
        capture_output=True, text=True, timeout=30, check=True)
    return json.loads(result.stdout)


def _text(markup):
    return ' '.join(html.unescape(re.sub(r'<[^>]+>', ' ', markup)).split())


def _lab(name, *machines, **extra):
    return {'display_name': name, 'enabled': True, 'templates': list(machines), **extra}


def _launch_texts(portal, *labs):
    portal.set_catalog(catalog(*labs))
    page = _render(portal.client('admin'))
    return {name: _text(markup).removeprefix('VMs to be created: ')
            for name, markup in page['launch'].items()}


@pytest.fixture
def clouds(monkeypatch):
    monkeypatch.setattr(importlib.import_module('app.config'), 'ENABLED_BACKENDS',
                        ('proxmox', 'aws', 'gcp'))


# Catches the page calling a cloud instance an LXC container and printing units
# without a number, "web-target (LXC, MB RAM, core)".
def test_a_cloud_machine_shows_its_provider_and_machine_type(portal, clouds):  # noqa: F811
    target = {'name': 'web-target', 'entry_point': True}

    texts = _launch_texts(
        portal,
        staff_lab('Google', [dict(target, gcp=GCP)], backend='gcp'),
        _lab('Amazon', dict(target, aws=AWS, backend='aws')))

    assert texts == {'Google': 'web-target (Google Cloud, e2-medium)',
                     'Amazon': 'web-target (AWS, t3.medium)'}


# Catches the Proxmox sizes of a machine described for several backends being
# shown for the instance, whose size they do not set.
def test_proxmox_sizes_are_not_shown_for_a_cloud_machine(portal, clouds):  # noqa: F811
    box = dict(machine('box', entry_point=True), gcp=GCP)

    texts = _launch_texts(portal, _lab('Here', box), _lab('There', box, backend='gcp'))

    assert texts == {'Here': 'box (QEMU, 1024MB RAM, 1 core)',
                     'There': 'box (Google Cloud, e2-medium)'}


def test_a_proxmox_machine_shows_only_what_the_catalog_has(portal):  # noqa: F811
    texts = _launch_texts(
        portal,
        _lab('Container', {'name': 'ct', 'entry_point': True, 'ostemplate': 'local:x',
                           'memory': 512, 'cores': 2}),
        _lab('No sizes', {'name': 'vm', 'type': 'qemu', 'entry_point': True}),
        _lab('Nested', {'name': 'generic', 'entry_point': True, 'memory': 512,
                        'proxmox': {'name': 'renamed', 'type': 'qemu', 'memory': 4096,
                                    'cores': 4}}))

    assert texts == {'Container': 'ct (LXC, 512MB RAM, 2 cores)',
                     'No sizes': 'vm (QEMU)',
                     'Nested': 'renamed (QEMU, 4096MB RAM, 4 cores)'}


# Catches a catalog mistake that hides every lab, or that is dressed up as LXC.
def test_a_lab_without_a_usable_backend_shows_the_machine_name_only(portal, clouds):  # noqa: F811
    texts = _launch_texts(
        portal,
        _lab('Mixed', dict(machine('a'), backend='proxmox'), {'name': 'b', 'backend': 'aws'}),
        _lab('No block', {'name': 'c'}, backend='gcp'))

    assert texts == {'Mixed': 'a b', 'No block': 'c (Google Cloud)'}


# Catches a lab that may land on several backends being described as if it ran
# on Proxmox, also when its order names clouds only.
def test_a_lab_with_a_deploy_order_shows_each_machine_it_may_get(portal, clouds):  # noqa: F811
    box = dict(machine('box', entry_point=True), gcp=GCP, aws=AWS)

    texts = _launch_texts(
        portal,
        _lab('Any', box, deploy_order=[{'backend': 'proxmox'}, {'backend': 'gcp'}]),
        _lab('Clouds', box, deploy_order=[{'backend': 'aws'}, {'backend': 'gcp'}]),
        _lab('Renamed', dict(box, proxmox={'name': 'renamed'}),
             deploy_order=[{'backend': 'proxmox'}, {'backend': 'gcp'}]),
        _lab('Broken', box, deploy_order=[{'backend': 'elsewhere'}]))

    assert texts == {
        'Any': 'box (QEMU, 1024MB RAM, 1 core; or Google Cloud, e2-medium)',
        'Clouds': 'box (AWS, t3.medium; or Google Cloud, e2-medium)',
        'Renamed': 'renamed (QEMU, 1024MB RAM, 1 core; or Google Cloud, e2-medium, named box)',
        'Broken': 'box'}


# Catches a Proxmox-only name being shown for the machine a cloud creates.
def test_a_proxmox_name_is_not_shown_for_a_cloud_machine(portal, clouds):  # noqa: F811
    box = dict(machine('generic', entry_point=True), gcp=GCP, proxmox={'name': 'renamed'})

    texts = _launch_texts(portal, _lab('Here', box), _lab('There', box, backend='gcp'))

    assert texts == {'Here': 'renamed (QEMU, 1024MB RAM, 1 core)',
                     'There': 'generic (Google Cloud, e2-medium)'}


# Catches My Labs showing a size a cloud machine may not have: the record's
# Proxmox defaults (2048 MB, 2 cores), or the machine type the catalog names
# today, which may have changed since the launch.
def test_my_labs_shows_only_the_provider_of_a_cloud_machine(portal):  # noqa: F811
    portal.set_catalog(catalog(
        _lab('Cloud Lab', {'name': 'target', 'entry_point': True, 'gcp': GCP}, backend='gcp')))
    portal.add_record(vmid=811, vm_name='student-member-box', template_name='Solo Lab/box',
                      created_by='member', student_name='member')
    with portal.app.app_context():
        db.session.get(VMRecord, 1).memory = 1024
        db.session.get(VMRecord, 1).cores = 1
        db.session.add(VMRecord(
            vmid=812, vm_name='cloud-812', vm_type='gcp', backend='gcp',
            node='zone-a', template_name='Cloud Lab/target', student_name='member',
            created_by_user_id=portal.ids['member'], memory=2048, cores=2,
            expires_at=datetime.now() + timedelta(hours=1)))
        db.session.commit()

    with registered_fake_backend('gcp'):
        labs = _render(portal.client('member'))['labs']

    sizes = {re.search(r'<code>([^<]+)</code>', row)[1]: (
                 _text(re.search(r'<span class="badge bg-info">.*?</span>', row)[0]),
                 _text(re.findall(r'<small>.*?</small>', row)[-1]))
             for row in re.findall(r'<tr class="[^"]*">.*?</tr>', labs, re.S)}
    assert sizes == {'student-member-box': ('QEMU', '1024MB RAM, 1 core'),
                     'cloud-812': ('Google Cloud', '-')}
    # A cloud lab has no jumpbox to connect through.
    assert labs.count('<td>SSH</td>') == 2 and 'jumpbox' not in labs
