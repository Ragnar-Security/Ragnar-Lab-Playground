import json
import shutil
import subprocess
from pathlib import Path

import pytest


ADMIN_JS = Path(__file__).resolve().parent.parent / 'static/js/koth-admin.js'
HARNESS = r'''
const fs = require('node:fs');
const vm = require('node:vm');
const elements = new Map();
const alerts = [];
let patch;
let activeReads = 0;
function element(id) {
  if (id === 'koth-flags') return null;
  if (!elements.has(id)) elements.set(id, {children: []});
  return elements.get(id);
}
function response(status, body) {
  return {status, ok: status === 200, json: async () => body};
}
const game = {id: 42, status: 'active', show_scoreboard: true, show_network_map: true};
const context = {
  document: {getElementById: element, querySelector: element},
  alert: message => alerts.push(message),
  fetch: async (path, opts) => {
    if (path === '/koth/api/games/current') {
      activeReads++;
      return response(200, {game});
    }
    if (path === '/koth/api/games/42' && opts.method === 'PATCH') {
      patch = JSON.parse(opts.body);
      return response(409, {error: 'settings are unavailable'});
    }
    if (path === '/templates') return response(200, {deployment_groups: []});
    if (path === '/admin/groups') return response(200, {groups: []});
    throw new Error(`Unexpected request: ${path}`);
  },
};
vm.runInNewContext(fs.readFileSync(0, 'utf8'), context);
setImmediate(async () => {
  const id = process.argv[1];
  const box = element(id);
  box.checked = false;
  try { await box.onchange({target: box}); } catch (_) {}
  const reloaded = element('koth-current-game').innerHTML.includes(`id="${id}" checked`);
  console.log(JSON.stringify({alerts, patch, activeReads, reloaded}));
});
'''


@pytest.mark.parametrize('checkbox,field', [
    ('t-score', 'show_scoreboard'), ('t-map', 'show_network_map'),
])
def test_failed_visibility_toggle_reports_error_and_reloads(checkbox, field):
    node = shutil.which('node')
    if node is None:
        pytest.skip('node is required to execute static/js')
    result = subprocess.run([node, '-e', HARNESS, checkbox], input=ADMIN_JS.read_text(encoding='utf-8'),
                            capture_output=True, text=True, check=True, timeout=5)
    state = json.loads(result.stdout)
    assert state['patch'] == {field: False}
    assert state['alerts'] == ['settings are unavailable']
    assert state['activeReads'] == 2
    assert state['reloaded']
