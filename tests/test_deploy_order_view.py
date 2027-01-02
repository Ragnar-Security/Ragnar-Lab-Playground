"""What staff and students see of a deploy_order: the admin page with live use
against each threshold, notes in the catalog listing, access notes on cards."""

import importlib

import pytest

from app import proxmox_service
from tests.test_admin_pages_js import DOM, _run
from tests.test_deploy_order_deploy import clock, deploy, world  # noqa: F401
from tests.test_vm_operations_js import _card

config = importlib.import_module('app.config')


@pytest.fixture
def view(world, monkeypatch):  # noqa: F811
    monkeypatch.setattr('app.routes.admin.load_template_config', lambda: world.catalog)
    monkeypatch.setattr('app.routes.templates.load_template_config', lambda: world.catalog)
    monkeypatch.setattr(proxmox_service, 'get_proxmox_connection',
                        lambda timeout=300: world.cluster)
    admin = world.user('root', admin=True)
    return lambda path='/admin/deploy-order': admin.get(path).get_json()


def uses(answer, order=0):
    return [[(use['used'], use['limit']) for use in tier['uses']]
            for tier in answer['orders'][order]['tiers']]


def test_live_use_against_every_threshold(world, view):  # noqa: F811
    world.lab()
    world.lab('Own', deploy_order=[{'backend': 'gcp', 'max_vms': 5}])
    world.order('proxmox', 'aws', proxmox={'max_memory_percent': 80, 'max_vms': 40},
                aws={'max_vms': 30})
    world.fill('aws', 3)
    assert deploy(world.user('s'))[1]['success']
    answer = view()
    # 8 of 64 GiB in use and 2 GiB promised to the new machine.
    assert uses(answer) == [[(15.6, 80), (1, 40)], [(3, 30)]]
    assert uses(answer, 1) == [[(0, 5)]]
    assert [order['name'] for order in answer['orders']] == [None, 'Own']
    assert answer['nodes'] == {'n1': 15.6}
    assert answer['backends'][0]['state'] == 'up'


def test_the_page_answers_while_a_backend_is_down(world, view):  # noqa: F811
    world.lab()
    world.order('proxmox', 'aws', proxmox={'max_memory_percent': 80})
    world.down('proxmox')
    assert deploy(world.user('s'))[1]['success']
    answer = view()
    assert uses(answer)[0] == [(None, 80)]
    [down] = [entry for entry in answer['backends'] if entry['state'] == 'down']
    assert (down['backend'], down['reason']) == ('Proxmox', 'no route to host')
    assert answer['counts'] == [{'deployment_group': 'Lab', 'outcome': 'placed',
                                 'backend': 'aws', 'count': 1}]
    assert answer['live'] == [{'owner': 's', 'deployment_group': 'Lab', 'backend': 'aws',
                               'tier': 2, 'replaced': False, 'machines': 1}]
    [event] = answer['events']
    assert event['skipped'] == [{'tier': 1, 'backend': 'proxmox', 'state': 'down',
                                 'reason': 'no route to host'}]


def test_an_unsettled_launch_is_listed_and_counted(world, view):  # noqa: F811
    world.lab()
    world.order('aws', aws={'max_vms': 5})
    world.aws.fail_create_after_launch = world.aws.lagging = True
    deploy(world.user('s'))
    answer = view()
    [launch] = answer['unsettled']
    assert (launch['backend'], launch['owner']) == ('aws', 's')
    assert uses(answer) == [[(1, 5)]]
    assert 'outcome is not known' in _run(RENDER_ORDER, answer)


def test_a_catalog_without_an_order_reads_no_provider(world, view, monkeypatch):  # noqa: F811
    world.lab()
    monkeypatch.setattr(proxmox_service, 'get_proxmox_connection',
                        lambda timeout=300: pytest.fail('read the cluster'))
    answer = view()
    assert answer['orders'] == [] and answer['catalog_notes'] == []
    assert 'config_notes' not in view('/templates')


def test_only_staff_see_the_order(world, view):  # noqa: F811
    world.lab('Group', group_mode=True)
    world.order('aws', 'proxmox')
    assert world.user('s').get('/admin/deploy-order').status_code == 403
    [note] = view('/templates')['config_notes']
    assert 'aws' in note and note in view()['catalog_notes']
    assert 'config_notes' not in world.user('t').get('/templates').get_json()


def test_an_access_note_shows_on_its_backends_cards_only(world, monkeypatch):  # noqa: F811
    monkeypatch.setattr(config, 'ACCESS_NOTES', {'aws': 'Use the second VPN profile.'})
    world.lab()
    world.order('proxmox', 'aws', proxmox={'max_vms': 1})
    notes = []
    for name in ('a', 'b'):
        client = world.user(name)
        deploy(client)
        [student] = client.get('/list').get_json()['students']
        notes.append(student['deployment_groups'][0].get('access_note'))
    assert notes == [None, 'Use the second VPN profile.']


# --- the pages ----------------------------------------------------------------

RENDER_ORDER = DOM + r"""
load('utils.js');
load('admin.js');
process.stdout.write(JSON.stringify(vm.runInContext(
  'deployOrderHtml(' + args[1] + ')', context)));
"""

RENDER_CARDS = DOM + r"""
context.setInterval = () => 0; context.clearInterval = () => {};
context.fetch = () => Promise.resolve({ json: () => Promise.resolve(JSON.parse(args[1])) });
(async () => {
  load('utils.js');
  load('vm-operations.js');
  vm.runInContext('loadVMList()', context);
  await settle();
  process.stdout.write(JSON.stringify(element('my-labs-content').innerHTML));
})();
"""

REPLACE = DOM + r"""
const posts = [];
context.setInterval = () => 0; context.clearInterval = () => {};
context.fetch = (url, options) => {
  posts.push(Object.fromEntries(options.body));
  return Promise.resolve({ json: () => Promise.resolve(JSON.parse(args[1])) });
};
(async () => {
  load('utils.js');
  load('vm-operations.js');
  context.deploymentGroupsData = {};
  element('deployment_group').value = 'Lab';
  element('admin-group-mode-fields').style.display = 'none';
  element('create-form').handlers.submit({ preventDefault() {} });
  await settle();
  const before = posts.length;
  element('start-replacement').handlers.click();
  await settle();
  process.stdout.write(JSON.stringify({ before, posts,
    shown: element('create-result').innerHTML }));
})();
"""


def test_the_admin_page_shows_use_state_and_escapes(world, view):  # noqa: F811
    world.lab('<b>Lab')
    world.order('proxmox', 'aws', proxmox={'max_memory_percent': 80}, aws={'max_vms': 30})
    world.down('proxmox')
    assert deploy(world.user('s'), '<b>Lab')[1]['success']
    html = _run(RENDER_ORDER, view())
    assert '? of 80 % memory' in html and '1 of 30 machines' in html
    assert 'no route to host' in html and 'use the next one' in html
    assert '<b>Lab' not in html and '&lt;b&gt;Lab' in html


def test_a_replacement_is_posted_only_after_the_click():
    result = _run(REPLACE, {'success': False, 'replacement_available': True,
                            'replacement_confirmation': 'exactly-this-offer',
                            'error': 'Your lab cannot be reached.'})
    assert result['before'] == 1
    assert [post.get('replacement_confirmation') for post in result['posts']] == [
        None, 'exactly-this-offer']
    assert 'Your lab cannot be reached.' in result['shown']


def test_a_lost_card_says_so_and_a_replaced_one_has_no_buttons():
    lost = _card('individual', student_name='s')
    lost['deployment_groups'][0].update(unreachable='Proxmox', access_note='<i>note')
    html = _run(RENDER_CARDS, {'success': True, 'students': [lost]})
    assert 'Proxmox cannot be reached right now' in html and 'destroy-lab-btn' in html
    assert '&lt;i&gt;note' in html
    lost['deployment_groups'][0]['replaced'] = True
    html = _run(RENDER_CARDS, {'success': True, 'students': [lost]})
    assert 'deleted as soon as its backend is back' in html
    assert 'destroy-lab-btn' not in html and 'extend-lab-btn' not in html
