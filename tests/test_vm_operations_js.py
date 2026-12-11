"""Run the real My Labs script under Node and observe what each button posts.

/extend and /destroy can only act on the deployment the browser names, so
the request body is the contract (ops#44). The harness stubs just enough DOM
for static/js/utils.js and static/js/vm-operations.js to render a /list
payload, then clicks each rendered Extend and Destroy button and records the
form it submits.
"""

import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest


ROOT = Path(__file__).resolve().parent.parent

HARNESS = r"""
const fs = require('fs');
const vm = require('vm');
const [utilsPath, opsPath, payloadJson] = process.argv.slice(1);

const elements = {};
function element(id) {
  if (!elements[id]) {
    elements[id] = { id, innerHTML: '', value: '', addEventListener() {},
                     querySelector() { return null; } };
  }
  return elements[id];
}

const unescape = (s) => s.replace(/&quot;/g, '"').replace(/&#39;/g, "'")
  .replace(/&lt;/g, '<').replace(/&gt;/g, '>').replace(/&amp;/g, '&');

// Rendered buttons, rebuilt from the markup the script wrote.
function buttons(className) {
  const html = element('my-labs-content').innerHTML;
  const found = [];
  const tag = new RegExp('<button[^>]*class="[^"]*\\b' + className + '\\b[^"]*"[^>]*>', 'g');
  for (const match of html.matchAll(tag)) {
    const dataset = {};
    for (const attr of match[0].matchAll(/data-([a-z-]+)="([^"]*)"/g)) {
      const key = attr[1].replace(/-([a-z])/g, (_, c) => c.toUpperCase());
      dataset[key] = unescape(attr[2]);
    }
    const button = { dataset, disabled: false, innerHTML: '', handlers: [],
                     addEventListener(type, fn) { if (type === 'click') this.handlers.push(fn); } };
    found.push(button);
  }
  return found;
}

const rendered = {};
const posts = [];
const context = {
  console, setTimeout() {}, setInterval() { return 0; }, clearInterval() {},
  confirm: () => true, alert() {}, FormData, URLSearchParams,
  navigator: {},
  document: {
    getElementById: element,
    addEventListener() {},
    querySelectorAll(selector) {
      const name = selector.replace(/^\./, '');
      if (!rendered[name]) rendered[name] = buttons(name);
      return rendered[name];
    },
  },
  fetch(url, options) {
    if (url === '/list') {
      return Promise.resolve({ json: () => Promise.resolve(JSON.parse(payloadJson)) });
    }
    posts.push({ url, form: Object.fromEntries(options.body.entries()) });
    return new Promise(() => {});
  },
};
context.window = context;
vm.createContext(context);
vm.runInContext(fs.readFileSync(utilsPath, 'utf8'), context);
vm.runInContext(fs.readFileSync(opsPath, 'utf8'), context);
vm.runInContext('loadVMList()', context);

setImmediate(() => setImmediate(() => {
  for (const name of ['.extend-lab-btn', '.destroy-lab-btn']) {
    for (const button of context.document.querySelectorAll(name)) {
      for (const handler of button.handlers) handler.call(button);
    }
  }
  process.stdout.write(JSON.stringify(posts));
}));
"""


def _card(scope, *, student_name, group_id=None):
    return {
        'student_name': student_name,
        'created_by_user_id': 1,
        'deployment_groups': [{
            'group_name': 'homework1',
            'deployment_scope': scope,
            'group_id': group_id,
            'vm_count': 1,
            'time_remaining_seconds': 600,
            'vms': [],
        }],
    }


def _button_posts(payload):
    node = shutil.which('node')
    if node is None:
        pytest.skip('node is required to execute static/js')
    result = subprocess.run(
        [node, '-e', HARNESS,
         str(ROOT / 'static/js/utils.js'),
         str(ROOT / 'static/js/vm-operations.js'),
         json.dumps(payload)],
        capture_output=True, text=True, timeout=30, check=True,
    )
    return json.loads(result.stdout)


def _identities(posts, url):
    return [(post['form']['deployment_group'],
             post['form']['student_name'],
             post['form'].get('deployment_scope'),
             post['form'].get('group_id'))
            for post in posts if post['url'] == url]


_PAYLOAD = {'success': True, 'students': [
    _card('individual', student_name='alice'),
    _card('group', student_name='team1', group_id=7),
    _card('group', student_name='team2', group_id=8),
]}


def test_each_extend_button_posts_its_own_deployment():
    posts = _button_posts(_PAYLOAD)

    assert _identities(posts, '/extend') == [
        ('homework1', 'alice', 'individual', ''),
        ('homework1', 'team1', 'group', '7'),
        ('homework1', 'team2', 'group', '8'),
    ]


def test_each_destroy_button_posts_its_own_deployment():
    posts = _button_posts(_PAYLOAD)

    assert _identities(posts, '/destroy') == [
        ('homework1', 'alice', 'individual', ''),
        ('homework1', 'team1', 'group', '7'),
        ('homework1', 'team2', 'group', '8'),
    ]


LAUNCH_HARNESS = r"""
const fs = require('fs');
const vm = require('vm');
const [utilsPath, opsPath, payloadJson, role] = process.argv.slice(1);

const elements = {};
function element(id) {
  if (!elements[id]) {
    elements[id] = { id, innerHTML: '', value: '', dataset: {}, options: [],
                     addEventListener() {}, querySelector() { return null; },
                     appendChild(child) { this.options.push(child); } };
  }
  return elements[id];
}

const context = {
  console: { log() {}, warn() {}, error() {} },
  setTimeout() {}, setInterval() { return 0; }, clearInterval() {},
  FormData, URLSearchParams, navigator: {},
  // 'late-*': the /auth/me answer arrives only after /templates has.
  currentUser: role.startsWith('late') ? undefined : { is_admin: role === 'admin' },
  document: {
    getElementById: element,
    addEventListener() {},
    createElement() { return { value: '', textContent: '', disabled: false }; },
    querySelectorAll() { return []; },
  },
  fetch(url) {
    return Promise.resolve({ json: () => Promise.resolve(JSON.parse(payloadJson)) });
  },
};
context.window = context;
if (role.startsWith('late')) {
  context.currentUserLoaded = new Promise((resolve) => setImmediate(() => {
    context.currentUser = { is_admin: role === 'late-admin' };
    resolve();
  }));
}
vm.createContext(context);
vm.runInContext(fs.readFileSync(utilsPath, 'utf8'), context);
vm.runInContext(fs.readFileSync(opsPath, 'utf8'), context);
vm.runInContext('loadDeploymentGroups()', context);

setImmediate(() => setImmediate(() => setImmediate(() => {
  const options = element('deployment_group').options.map(
    (o) => ({ value: o.value, text: o.textContent, disabled: o.disabled }));
  process.stdout.write(JSON.stringify(options));
})));
"""


def _launch_options(groups, *, role='student'):
    node = shutil.which('node')
    if node is None:
        pytest.skip('node is required to execute static/js')
    payload = {'success': True, 'deployment_groups': groups}
    result = subprocess.run(
        [node, '-e', LAUNCH_HARNESS,
         str(ROOT / 'static/js/utils.js'),
         str(ROOT / 'static/js/vm-operations.js'),
         json.dumps(payload), role],
        capture_output=True, text=True, timeout=30, check=True,
        env={**os.environ, 'TZ': 'UTC'},
    )
    return {option['value']: option for option in json.loads(result.stdout)}


def _group(name, available=None):
    group = {'display_name': name, 'description': '', 'template_count': 1,
             'templates': [], 'group_mode': False}
    if available is not None:
        group['available'] = available
    return group


# Catches the launch page offering Deploy on a lab outside its window, or
# hiding when it opens.
def test_js_opens_and_closed_states():
    groups = [
        _group('Plain'),
        _group('Open', {'state': 'open', 'opens_at': '2027-01-01T00:00:00+00:00', 'closes_at': None}),
        _group('Soon', {'state': 'not_yet', 'opens_at': '2027-02-01T13:00:00+00:00', 'closes_at': None}),
        _group('Over', {'state': 'closed', 'opens_at': None, 'closes_at': '2027-01-01T00:00:00+00:00'}),
    ]
    student = _launch_options(groups)
    assert student['Plain'] == {'value': 'Plain', 'text': 'Plain (1 VM)', 'disabled': False}
    assert student['Open'] == {'value': 'Open', 'text': 'Open (1 VM)', 'disabled': False}
    assert student['Soon']['disabled'] is True
    assert student['Soon']['text'].startswith('Soon (1 VM) - Opens ')
    assert '2027' in student['Soon']['text']
    assert student['Over'] == {'value': 'Over', 'text': 'Over (1 VM) - Closed', 'disabled': True}

    admin = _launch_options(groups, role='admin')
    # Admins may deploy outside the window; the label still says why students cannot.
    assert admin['Over'] == {'value': 'Over', 'text': 'Over (1 VM) - Closed', 'disabled': False}
    assert admin['Soon']['disabled'] is False


# Catches options rendered before the role is known (an admin seeing a valid
# closed lab disabled until a reload), and a malformed window left launchable.
def test_js_waits_for_the_role_and_disables_malformed_windows():
    groups = [
        _group('Over', {'state': 'closed', 'opens_at': None, 'closes_at': '2027-01-01T00:00:00+00:00'}),
        _group('Broken', {'state': 'invalid', 'opens_at': None, 'closes_at': None}),
    ]
    admin = _launch_options(groups, role='late-admin')
    assert admin['Over']['disabled'] is False
    assert admin['Broken'] == {'value': 'Broken', 'text': 'Broken (1 VM) - Not available',
                               'disabled': True}
    student = _launch_options(groups, role='late-student')
    assert student['Over']['disabled'] is True and student['Broken']['disabled'] is True


# Catches a staff-managed card still offering Extend and Destroy to a member.
def test_js_hides_buttons_on_read_only_card():
    read_only = _card('group', student_name='team1', group_id=7)
    read_only['deployment_groups'][0]['read_only'] = True
    payload = {'success': True, 'students': [
        read_only,
        _card('group', student_name='team2', group_id=8),
    ]}

    posts = _button_posts(payload)

    for url in ('/extend', '/destroy'):
        assert _identities(posts, url) == [('homework1', 'team2', 'group', '8')]
