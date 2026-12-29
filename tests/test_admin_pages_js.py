"""Run the real admin scripts under Node and observe what they tell the
administrator and send to the server."""

import json
import shutil
import subprocess
from pathlib import Path

import pytest


STATIC_JS = Path(__file__).resolve().parent.parent / 'static' / 'js'

# Just enough DOM: one element per id, listeners kept by type, and a FormData
# that, like a browser's, leaves disabled inputs out of a submitted form.
DOM = r"""
const fs = require('fs');
const vm = require('vm');
const args = process.argv.slice(1);
const elements = {};
function element(id) {
  if (!elements[id]) {
    elements[id] = {
      id, innerHTML: '', textContent: '', style: {}, dataset: {}, checked: true,
      handlers: {},
      addEventListener(type, fn) { this.handlers[type] = fn; },
      appendChild() {}, blur() {},
      querySelector(selector) { return element(id + ' ' + selector); },
      querySelectorAll() { return []; },
    };
  }
  return elements[id];
}
const unescape = (s) => s.replace(/&quot;/g, '"').replace(/&#39;/g, "'")
  .replace(/&lt;/g, '<').replace(/&gt;/g, '>').replace(/&amp;/g, '&');
class FormData {
  constructor(form) {
    this.fields = [];
    if (!form) return;
    for (const [tag] of form.markup().matchAll(/<input[^>]*>/g)) {
      const name = tag.match(/ name="([^"]*)"/);
      if (name && !/\sdisabled[\s\/>]/.test(tag)) {
        this.fields.push([name[1], unescape(tag.match(/ value="([^"]*)"/)[1])]);
      }
    }
  }
  append(name, value) { this.fields.push([name, value]); }
  set(name, value) {
    this.fields = this.fields.filter(([field]) => field !== name);
    this.append(name, value);
  }
  [Symbol.iterator]() { return this.fields[Symbol.iterator](); }
}
const context = {
  console, FormData, alert() {}, confirm: () => true,
  document: {
    getElementById: element, addEventListener() {},
    createElement: () => element('created'), querySelectorAll: () => [],
  },
};
context.window = context;
vm.createContext(context);
const load = (name) => vm.runInContext(fs.readFileSync(args[0] + '/' + name, 'utf8'), context);
const settle = async () => { for (let i = 0; i < 5; i++) await new Promise(setImmediate); };
"""

SAVE_GROUP = DOM + r"""
const group = JSON.parse(args[1]);
const sent = [];
context.fetch = (url, options) => {
  if (options.method === 'PUT') sent.push(JSON.parse(options.body));
  const body = url === '/admin/groups' ? { groups: [group] }
    : url.endsWith('/members') ? { members: [] } : { group };
  return Promise.resolve({ ok: true, status: 200, json: () => Promise.resolve(body) });
};
const edit = element('edit-button');
edit.dataset.id = '7';
element('groups-table tbody').querySelectorAll =
  (selector) => (selector === '.js-view' ? [edit] : []);
const form = element('group-edit-form');
form.markup = () => element('group-detail-body').innerHTML;
(async () => {
  load('utils.js');
  load('student-groups.js');
  await context.StudentGroupsAdmin.loadGroups();
  edit.handlers.click({ currentTarget: edit });
  await settle();
  form.handlers.submit({ preventDefault() {}, target: form });
  await settle();
  process.stdout.write(JSON.stringify(sent));
})();
"""

DELETE_GROUP = DOM + r"""
const refusal = JSON.parse(args[1]);
const asked = [], told = [], sent = [];
context.confirm = (text) => { asked.push(text); return false; };
context.alert = (text) => { told.push(text); };
context.fetch = (url, options) => {
  if (options.method === 'DELETE') {
    sent.push(url);
    return Promise.resolve({ ok: false, status: 409, json: () => Promise.resolve(refusal) });
  }
  return Promise.resolve({ ok: true, status: 200, json: () => Promise.resolve({ groups: [] }) });
};
const remove = element('delete-button');
remove.dataset.id = '7';
element('groups-table tbody').querySelectorAll =
  (selector) => (selector === '.js-delete' ? [remove] : []);
(async () => {
  load('utils.js');
  load('student-groups.js');
  await context.StudentGroupsAdmin.loadGroups();
  remove.handlers.click();
  await settle();
  process.stdout.write(JSON.stringify({ asked: asked.length, told, sent }));
})();
"""

TEST_ALERTS = DOM + r"""
context.fetch = () => Promise.resolve(
  { ok: true, json: () => Promise.resolve(JSON.parse(args[1])) });
(async () => {
  load('utils.js');
  load('admin.js');
  element('test-alerts-form').handlers.submit({ preventDefault() {} });
  await settle();
  process.stdout.write(JSON.stringify(element('test-alerts-result').innerHTML));
})();
"""


def _run(script, payload):
    node = shutil.which('node')
    if node is None:
        pytest.skip('node is required to execute static/js')
    result = subprocess.run(
        [node, '-e', script, str(STATIC_JS), json.dumps(payload)],
        capture_output=True, text=True, encoding='utf-8', timeout=30, check=True)
    return json.loads(result.stdout)


def _saved_group(active_vm_count):
    [body] = _run(SAVE_GROUP, {
        'id': 7, 'name': 'team-7', 'display_name': 'Team Seven', 'description': '',
        'member_count': 0, 'entry_vlan_tag': 307, 'internal_vlan_tag': 407,
        'active_vm_count': active_vm_count})
    assert body['display_name'] == 'Team Seven'
    return body


# Catches the locked VLAN inputs being sent as null, which the server refuses
# as a VLAN change while the group has machines.
def test_a_group_with_machines_is_saved_without_its_vlans():
    body = _saved_group(active_vm_count=2)

    assert 'entry_vlan_tag' not in body
    assert 'internal_vlan_tag' not in body


def test_a_group_without_machines_is_saved_with_its_vlans():
    body = _saved_group(active_vm_count=0)

    assert (body['entry_vlan_tag'], body['internal_vlan_tag']) == (307, 407)


# Catches a refusal no confirmation can lift being offered as "destroy 0 VMs?".
def test_deleting_a_group_asks_only_when_its_machines_are_the_obstacle():
    refused = _run(DELETE_GROUP, {'error': 'A deployment of this group is running.'})
    assert refused == {'asked': 0, 'told': ['A deployment of this group is running.'],
                       'sent': ['/admin/groups/7']}

    has_machines = _run(DELETE_GROUP, {'error': 'group has active VMs', 'active_vm_count': 2})
    assert has_machines == {'asked': 1, 'told': [], 'sent': ['/admin/groups/7']}


def _alerts_page(**results):
    channels = {name: {'status': 'sent'} for name in ('file', 'database', 'email', 'webhook')}
    channels.update(results)
    return _run(TEST_ALERTS, {'success': True, 'results': channels})


def test_alerts_page_tells_skipped_from_sent_and_failed():
    page = _alerts_page(
        email={'status': 'skipped', 'error': 'not configured'},
        webhook={'status': 'failed', 'error': 'HTTPError, HTTP 404 <b>'})

    lines = page.split('<br>')
    [email] = [line for line in lines if 'Email Alert' in line]
    [webhook] = [line for line in lines if 'Webhook Alert' in line]
    [file_log] = [line for line in lines if 'File Logging' in line]
    assert 'Skipped' in email
    assert 'Failed' in webhook
    assert 'Sent' in file_log
    assert 'not configured' in page
    assert 'HTTPError, HTTP 404 &lt;b&gt;' in page
    assert 'alert-success' not in page


def test_alerts_page_is_green_only_when_every_channel_was_sent():
    assert 'alert-success' in _alerts_page()
    partial = _alerts_page(email={'status': 'partial', 'error': 'refused gone@example.edu'})
    assert 'Partly sent' in partial and 'alert-success' not in partial
    assert 'alert-success' not in _alerts_page(webhook={'status': 'skipped'})
