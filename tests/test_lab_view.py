"""GET /api/labs, compared with the examples the pages are built on."""

import copy
import importlib
import threading
import time
from datetime import datetime

import pytest
from sqlalchemy import event

from app import backend_health, proxmox_service
from app.backends.base import BackendUnreachable
from app.models import BackendHealth, LaunchClaim, VMRecord, db
from app.routes import utils
from tests.lab_api import LAB, STAFF_LAB, cases, check
from tests.lab_portal import LONG_LOGIN, portal, soon  # noqa: F401

LABS = {name: example['lab'] for name, example in cases('labs').items()}
SCOPES = {name: example['scope'] for name, example in cases('labs').items()}


def _same(answer, example):
    """Equal, but for the seconds that have passed meanwhile. Nothing was done with
    these labs yet, so the id of their terminal is not that of a job."""
    left, wanted = answer['seconds_left'], example['seconds_left']
    assert (left is None) is (wanted is None)
    if left is not None:
        assert wanted - 60 <= left <= wanted
    assert answer['terminal'] == answer['launch']
    assert {**answer, 'seconds_left': wanted, 'terminal': example['terminal']} == example


def _down(backend, *, reachable=False):
    db.session.merge(BackendHealth(
        backend=backend, state=backend_health.DOWN, reachable=reachable, reason='no answer',
        since=soon(), checked_at=soon().timestamp(), probing_until=0))
    db.session.commit()


def test_staff_see_every_lab_as_the_examples_say(portal):
    portal.seed_all()
    silent = {LABS[name]['launch'] for name in ('all_unreachable', 'all_replaced')}

    def answer():
        labs = portal.get('staff', '/api/labs?scope=all')['labs']
        check(labs, [STAFF_LAB])
        return {lab['launch']: lab for lab in labs}
    # In the preview AWS is down, with some of its labs up all the same.
    while_down = answer()
    portal.run(lambda: (BackendHealth.query.delete(), db.session.commit()))
    while_up = answer()
    examples = {lab['launch']: copy.deepcopy(lab) for name, lab in LABS.items()
                if SCOPES[name] == 'all'}
    # Nobody has seen the address of these machines before.
    for host in examples[LABS['all_unreachable']['launch']]['hosts']:
        host.update(address=None, start=None)
    assert set(while_up) == set(while_down) == set(examples)
    for launch, example in examples.items():
        _same((while_down if launch in silent else while_up)[launch], example)


# Each example that a person reads about their own labs.
HAS_ORDER = ('deploy_order', 'deploy_order_differs', 'replaced')
UNREACHABLE = ('unreachable', 'replaced')


@pytest.mark.parametrize('name', [name for name, scope in SCOPES.items() if scope == 'mine'])
def test_a_person_sees_their_lab_as_the_example_says(portal, name, monkeypatch):
    example = copy.deepcopy(LABS[name])
    config = importlib.import_module('app.config')
    if name == 'access_note':
        monkeypatch.setitem(config.ACCESS_NOTES, 'gcp', example['access_note'])
    if name == 'no_vpn':
        monkeypatch.setitem(portal.app.config, 'VPN_MODE', 'none')
    seeded = copy.deepcopy(example)
    if name in UNREACHABLE:
        for host in seeded['hosts']:
            host['state'] = 'up'
    values = {'deploy_tier': 2} if name in HAS_ORDER else {}
    if example['managed_by_staff']:
        values['created_by_user_id'] = portal.run(lambda: portal.user_id('staff'))
    numbers = portal.add_lab(
        seeded, backend='aws' if name in HAS_ORDER else None,
        owner='team-1' if example['group'] else 'student',
        first_id=int(example['launch'].partition('record-')[2] or 1), **values)
    if name == 'broken':
        portal.proxmox.corrupt_config.add(9000 + numbers[1])
        portal.proxmox.guests[9000 + numbers[1]]['status'] = 'unknown'
    if name == 'unknown':
        verify = utils._verify_vm_exists
        monkeypatch.setattr(utils, '_verify_vm_exists', lambda proxmox, node, vmid, *rest, **more: (
            (utils.VM_UNKNOWN, 'timeout') if vmid == 9000 + numbers[1]
            else verify(proxmox, node, vmid, *rest, **more)))
    login = 'staff' if name == 'launched_by_staff' else 'student'
    if name in UNREACHABLE:
        portal.get(login, '/api/labs')
        portal.run(lambda: _down('aws'))
    [lab] = portal.get(login, '/api/labs')['labs']
    check(lab, LAB)
    _same(lab, example)


# Catches an address that is sent although only staff may read it.
def test_the_address_of_a_hidden_host_stays_hidden_from_its_owner(portal):
    portal.add_lab(LABS['masked'])
    client = portal.client('student')
    for path in ('/api/labs', '/api/vms/9001'):
        text = client.get(path).get_data(as_text=True)
        assert '10.201.4.xxx' in text and '10.201.4.77' not in text
    [lab] = portal.get('staff', '/api/labs?scope=all')['labs']
    assert lab['hosts'][0]['address'] == '10.201.4.77' and not lab['hosts'][0]['masked']


# Catches mask_ip being looked up by the wrong name: on Proxmox a nested block
# may give the machine another one.
def test_a_host_stays_hidden_when_proxmox_gives_it_another_name(portal, monkeypatch):
    from app import lab_view
    catalog = {'deployment_groups': [{'display_name': 'Small Domain', 'templates': [
        {'name': 'controller', 'mask_ip': True, 'proxmox': {'name': 'dc01', 'type': 'qemu'}}]}]}
    monkeypatch.setattr(lab_view, 'load_template_config', lambda: catalog)
    portal.add_lab(LABS['masked'])
    [lab] = portal.get('student', '/api/labs')['labs']
    assert lab['hosts'][0]['address'] == '10.201.4.xxx'


# Catches an address that staff show to everybody by renaming or removing a lab
# that still runs, and a rule that holds for one of the answers only.
@pytest.mark.parametrize('stored, in_catalog, is_hidden', [
    (True, None, True), (True, False, True), (False, None, False), (False, False, False),
    # Hiding the address in the catalog works for labs that run already.
    (False, True, True),
    # From before this was recorded: the catalog decides.
    (None, True, True), (None, False, False), (None, None, False)])
def test_what_was_hidden_at_launch_stays_hidden(portal, monkeypatch, stored, in_catalog, is_hidden):
    catalog = {'deployment_groups': [] if in_catalog is None else [
        {'display_name': 'Small Domain', 'templates': [{'name': 'dc01', 'mask_ip': in_catalog}]}]}
    for module in ('app.lab_view', 'app.routes.vm_listing'):
        monkeypatch.setattr(f'{module}.load_template_config', lambda: catalog)
    example = copy.deepcopy(LABS['masked'])
    example['hosts'] = example['hosts'][:1]
    portal.add_lab(example, address_hidden=stored)
    for login, hidden in (('student', is_hidden), ('staff', False)):
        client = portal.client(login)
        for path in (f"/api/labs?scope={'all' if login == 'staff' else 'mine'}", '/api/vms/9001'):
            text = client.get(path).get_data(as_text=True)
            assert ('10.201.4.xxx' in text, '10.201.4.77' in text) == (hidden, not hidden), path


# Catches "up" for a machine that nobody has seen running, and "off" for one that
# is being started.
@pytest.mark.parametrize('status, state', [
    ('pending', 'unknown'), ('staging', 'unknown'), ('starting', 'unknown'), ('running', 'up'),
    ('stopping', 'off'), ('stopped', 'off')])
def test_a_machine_in_a_cloud_is_up_when_it_runs(portal, monkeypatch, status, state):
    portal.add_lab(LABS['recon'])
    monkeypatch.setattr(portal.clouds['gcp'], 'status', lambda ref: status)
    [lab] = portal.get('student', '/api/labs')['labs']
    assert [host['state'] for host in lab['hosts']] == [state]
    assert lab['state'] == state


@pytest.mark.parametrize('index', ['fails', 'lacks the state'])
def test_a_machine_whose_power_is_not_known_is_not_called_up(portal, monkeypatch, index):
    portal.add_lab(LABS['ends_soon'], created_at=soon(minutes=-2))
    read = proxmox_service.get_cluster_vm_index

    def says_little(*arguments, **values):
        found = read(*arguments, **values)
        if index == 'fails':
            raise ConnectionError('no answer')
        return {vmid: {**entry, 'status': None} for vmid, entry in found.items()}
    monkeypatch.setattr(proxmox_service, 'get_cluster_vm_index', says_little)
    [lab] = portal.get('student', '/api/labs')['labs']
    assert lab['hosts'][0]['state'] == 'unknown' and lab['state'] == 'unknown'


# Catches a lab that is called off, or unknown, right after the job has said that
# its machines were started.
@pytest.mark.parametrize('listed', [None, 'stopped'])
def test_a_machine_that_was_just_launched_is_asked_itself(portal, monkeypatch, listed):
    [number] = portal.add_lab(LABS['ends_soon'])
    read = proxmox_service.get_cluster_vm_index

    def old_inventory(*arguments, **values):
        return {vmid: {**entry, 'status': listed} for vmid, entry in
                read(*arguments, **values).items()}
    monkeypatch.setattr(proxmox_service, 'get_cluster_vm_index', old_inventory)
    [lab] = portal.get('student', '/api/labs')['labs']
    assert lab['hosts'][0]['state'] == 'up'

    portal.run(lambda: (VMRecord.query.filter_by(id=number).update(
        {'created_at': soon(minutes=-2)}), db.session.commit()))
    [lab] = portal.get('student', '/api/labs')['labs']
    assert lab['hosts'][0]['state'] == ('off' if listed else 'unknown')


# Catches a class that launches at once and then waits half a minute for its list,
# and every open page asking about every machine again.
def test_many_new_machines_are_asked_together_and_for_everybody(portal, monkeypatch):
    for number in range(1, 41):
        portal.add_lab({**LABS['ends_soon'], 'launch': f'{number:032x}'}, first_id=number)
    read, handle = proxmox_service.get_cluster_vm_index, portal.proxmox.handle
    lock, asked, at_work, most = threading.Lock(), [], set(), []

    def old_inventory(*arguments, **values):
        return {vmid: {**entry, 'status': 'stopped'} for vmid, entry in
                read(*arguments, **values).items()}

    def slow(method, parts, kwargs):
        if parts[-1] != 'current':
            return handle(method, parts, kwargs)
        with lock:
            asked.append(parts[3])
            at_work.add(parts[3])
            most.append(len(at_work))
        time.sleep(0.5)
        with lock:
            at_work.discard(parts[3])
        return handle(method, parts, kwargs)
    monkeypatch.setattr(proxmox_service, 'get_cluster_vm_index', old_inventory)
    monkeypatch.setattr(portal.proxmox, 'handle', slow)

    def states():
        labs = portal.get('staff', '/api/labs?scope=all')['labs']
        return [lab['hosts'][0]['state'] for lab in labs]
    began = time.monotonic()
    first = states()
    assert time.monotonic() - began < 5
    assert len(first) == 40 and set(first) == {'up', 'unknown'}
    assert set(states()) == {'up'}
    assert sorted(asked) == sorted(set(asked)) and len(asked) == 40
    assert max(most) <= 8


def test_a_host_on_both_networks_is_reached_at_the_outer_one(portal):
    portal.add_lab(LABS['ends_soon'])
    # The guest agent lists its cards in any order.
    portal.proxmox.guests[9001]['ips'] = ['10.104.1.50', '10.104.0.21']
    [lab] = portal.get('student', '/api/labs')['labs']
    assert lab['hosts'][0]['address'] == '10.104.0.21'


def test_a_place_that_answers_but_cannot_be_reached_is_called_that(portal):
    portal.add_lab(LABS['ends_soon'])
    portal.run(lambda: _down('proxmox', reachable=True))
    [lab] = portal.get('student', '/api/labs')['labs']
    assert lab['state'] == 'up'
    [notice] = lab['notices']
    assert notice['kind'] == 'unreachable' and 'you cannot connect' in notice['text']


# Catches one dead backend costing a timeout for every one of its machines.
def test_a_place_that_stops_answering_is_asked_once(portal, monkeypatch):
    portal.add_lab(LABS['cloud_two_networks'])
    asked = []

    def silent(ref):
        asked.append(ref.vmid)
        raise BackendUnreachable('no answer')
    monkeypatch.setattr(portal.clouds['aws'], 'status', silent)
    [lab] = portal.get('student', '/api/labs')['labs']
    assert {host['state'] for host in lab['hosts']} == {'unknown'}
    assert portal.run(lambda: VMRecord.query.count()) == 2


# Every open page asks again and again. One more machine must not mean one more
# query, and no connection to the database may wait for a provider.
def test_labs_need_the_same_queries_for_many_machines(portal, monkeypatch):
    status, is_open = portal.clouds['aws'].status, []

    def look(ref):
        is_open.append(db.session().in_transaction())
        return status(ref)
    monkeypatch.setattr(portal.clouds['aws'], 'status', look)

    def queries():
        statements = []
        with portal.app.app_context():
            engine = db.engine

        def count(_conn, _cursor, statement, *_rest):
            statements.append(statement)
        event.listen(engine, 'before_cursor_execute', count)
        try:
            portal.get('student', '/api/labs')
        finally:
            event.remove(engine, 'before_cursor_execute', count)
        return statements
    lab = LABS['cloud_two_networks']
    one_host = {**lab, 'hosts': lab['hosts'][:1]}
    portal.add_lab(one_host, owner='team-1')
    one = queries()
    for number in range(2, 6):
        portal.add_lab({**lab, 'launch': str(number) * 32}, owner='team-1', first_id=10 * number)
    many = queries()
    assert len(many) == len(one), many
    assert len(is_open) == 10 and not any(is_open)


# Catches a record deleted after one look, and one that is kept for ever.
def test_a_machine_that_is_gone_is_left_out_and_closed_after_a_second_look(portal, monkeypatch):
    portal.add_lab(LABS['up'])
    del portal.proxmox.guests[9002]
    [lab] = portal.get('student', '/api/labs')['labs']
    assert [host['name'] for host in lab['hosts']] == ['attacker', 'files']
    assert portal.run(lambda: VMRecord.query.count()) == 3
    monkeypatch.setattr(utils, 'ORPHAN_CONFIRM_SECONDS', 0)
    monkeypatch.setattr(proxmox_service, 'VM_INDEX_MAX_AGE', 0)
    portal.get('student', '/api/labs')
    assert portal.run(lambda: VMRecord.query.count()) == 2


def test_whose_labs_are_listed(portal):
    portal.seed_all()

    def names(login, scope='mine'):
        return {lab['launch'] for lab in portal.get(login, f'/api/labs?scope={scope}')['labs']}
    of = {name: lab['launch'] for name, lab in LABS.items()}
    assert names('student') == {of[name] for name in (
        'up', 'ends_soon', 'recon', 'group_through', 'staff_managed', 'long_name', 'hostile_name')}
    # What a failed launch left is not among the labs of its owner.
    assert names('student03') == {of['all_unreachable'], of['all_replaced']}
    assert names('staff') == {of['all_managed']}
    assert names(LONG_LOGIN) == {of['all_legacy']}
    assert portal.client('student').get('/api/labs?scope=all').status_code == 403
    assert portal.app.test_client().get('/api/labs').status_code == 401


def test_nothing_is_kept_by_the_browser(portal):
    for path in ('/api/labs', '/api/jobs'):
        assert portal.client('student').get(path).headers['Cache-Control'] == 'private, no-store'


# Catches staff being told that a launch is settled while it is not, and a lab or
# owner that is not named as on the rest of the page.
def test_launches_that_are_not_settled_are_as_the_examples_say(portal):
    portal.seed_all()
    answer = portal.get('staff', '/api/jobs?scope=all')['unsettled']
    examples = {example['unsettled']['deployment']: example['unsettled']
                for example in cases('unsettled').values()}
    assert len(answer) == 3
    for launch in answer:
        example = examples[launch['deployment']]
        assert {key: launch[key] for key in ('place', 'owner', 'lab')} == {
            key: example[key] for key in ('place', 'owner', 'lab')}
        assert launch['machines'] == example['machines']
        sent_at = portal.run(lambda: LaunchClaim.query.filter_by(
            deployment_id=launch['deployment']).first().sent_at)
        assert abs(datetime.fromisoformat(launch['since']).timestamp() - sent_at) < 1
