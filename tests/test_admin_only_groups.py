"""`admin_only` deployment groups: labs only staff deploy onto a student group.

Members see such a lab read-only; nobody but an admin deploys, extends or
destroys it. The protection is the record's `staff_managed` bit, so a later
catalog edit cannot lift it.

Every route runs through production code. Only the Proxmox API is a fake
(`FakeProxmox`), so a test reads what the cluster now holds instead of a list
of mock calls.
"""

import copy
import json
import os
import threading
from contextlib import contextmanager
from datetime import datetime, timedelta

import pytest
import yaml
from sqlalchemy import update

from app.backends import register_backend_factory
from app.backends.base import VMSpec
from app.backends.proxmox import ProxmoxBackend
from app.models import (
    KothBox, KothGame, StudentGroup, StudentGroupMember, User, VMRecord, db,
)
from app.routes import vm_creation
from app.template_manager import validate_template_config
from tests.backends.fake_backend import registered_fake_backend
from tests.test_live_contract_guards import FakeProxmox
from tests.test_network_protection import record_verified_protection


TEMPLATE_VMID = 9001
NOT_AVAILABLE = 'This lab is not available to you.'
STAFF_MANAGED = 'This lab is managed by staff.'
GROUP_CHANGED = 'Your group changed; reload and try again'


def machine(name, *, entry_point=False, internal_nic=True):
    entry = {'name': name, 'type': 'qemu', 'memory': 1024, 'cores': 1,
             'storage': 10, 'entry_point': entry_point,
             'template_locations': {'node1': TEMPLATE_VMID}}
    if not internal_nic:
        entry['internal_nic'] = False
    return entry


def ordinary_lab(name='Ordinary Lab', machines=None):
    return {'display_name': name, 'enabled': True, 'group_mode': True,
            'uptime_minutes': 60, 'extend_time_minutes': 30,
            'templates': machines or [machine('entry', entry_point=True)]}


def staff_lab(name='Staff Lab', machines=None, **extra):
    group = {'display_name': name, 'enabled': True, 'group_mode': True,
             'admin_only': True, 'uptime_minutes': 60, 'extend_time_minutes': 30,
             'templates': machines or [
                 machine('target', entry_point=True, internal_nic=False)]}
    group.update(extra)
    return group


def solo_lab(name='Solo Lab', machines=None):
    return {'display_name': name, 'enabled': True, 'uptime_minutes': 60,
            'extend_time_minutes': 30,
            'templates': machines or [machine('box', entry_point=True)]}


def catalog(*groups):
    return {'deployment_groups': [copy.deepcopy(group) for group in groups]}


DEFAULT_CATALOG = catalog(ordinary_lab(), staff_lab(), solo_lab())


# The first line of the notes of every guest that any portal finished.
MADE_HERE = 'Expires: 2030-01-01T00:00:00'
KNOWN_LAUNCH = 'f' * 32


class Portal:
    """One portal with four students, two groups and a fake Proxmox cluster."""

    def __init__(self, app, fake, catalog_path):
        self.app = app
        self.fake = fake
        self.catalog_path = catalog_path
        self.ids = {}

    def set_catalog(self, config):
        self.catalog_path.write_text(yaml.safe_dump(config), encoding='utf-8')

    def client(self, login=None):
        client = self.app.test_client()
        if login is not None:
            with client.session_transaction() as session:
                session['user_id'] = self.ids[login]
                session['session_version'] = 1
        return client

    def add_record(self, *, vmid, vm_name, template_name, created_by,
                   student_name, owner_group=None, staff_managed=False,
                   expires_in=timedelta(minutes=30), guest=True,
                   deployment_id=None, destroyed=False):
        with self.app.app_context():
            now = datetime.now()
            record = VMRecord(
                vmid=vmid, vm_name=vm_name, vm_type='qemu', node='node1',
                template_name=template_name, student_name=student_name,
                created_by_user_id=self.ids[created_by],
                owner_group_id=self.ids[owner_group] if owner_group else None,
                created_at=now, expires_at=now + expires_in,
                is_entry_point=True, staff_managed=staff_managed,
                deployment_id=deployment_id, destroyed=destroyed)
            db.session.add(record)
            db.session.commit()
        if guest:
            self.fake.add_guest(vmid, vm_name, node='node1', status='running')
        return vmid

    def leftover(self, vmid, name, lab='Ordinary Lab'):
        """The machine of a failed launch of team-a, with its cleanup record."""
        self.add_record(
            vmid=vmid, vm_name=name,
            template_name=f'failed-deploy-leftover/{lab}/{name.rsplit("-", 1)[1]}',
            created_by='member', student_name='team-a', owner_group='team-a', guest=False,
            deployment_id=KNOWN_LAUNCH)
        self.fake.add_guest(vmid, name, node='node1',
                            description=f'{MADE_HERE}\nDeployment: {KNOWN_LAUNCH} g1')
        self.fake.guests[vmid]['config']['vmgenid'] = 'g1'

    def survivor(self, vmid, name):
        """The same machine, as long as only the survivor file knows it."""
        self.fake.add_guest(vmid, name, node='node1',
                            description=f'{MADE_HERE}\nDeployment: {KNOWN_LAUNCH} g1')
        self.fake.guests[vmid]['config']['vmgenid'] = 'g1'
        _write_survivor(os.environ['UNTRACKED_SURVIVORS_FILE'], vmid=vmid, vm_name=name,
                        template_name='failed-deploy-leftover/Ordinary Lab/entry',
                        owner_group_id=self.ids['team-a'], deployment_id=KNOWN_LAUNCH)

    def record(self, vmid):
        with self.app.app_context():
            row = VMRecord.query.filter_by(vmid=vmid).one()
            return {'destroyed': row.destroyed, 'expires_at': row.expires_at,
                    'staff_managed': row.staff_managed,
                    'owner_group_id': row.owner_group_id}

    def clones(self):
        return [call for call in self.fake.calls
                if call[0] == 'POST' and call[1][-1:] == ('clone',)]

    def deletes(self):
        return [call for call in self.fake.calls if call[0] == 'DELETE']

    def staff_record(self, vmid=802):
        """team-a's live staff-managed deployment of Staff Lab."""
        return self.add_record(
            vmid=vmid, vm_name='group-team-a-target',
            template_name='Staff Lab/target', created_by='admin',
            student_name='team-a', owner_group='team-a', staff_managed=True)

    def ordinary_record(self, vmid=801, created_by='member'):
        """team-a's live ordinary deployment of Ordinary Lab."""
        return self.add_record(
            vmid=vmid, vm_name='group-team-a-entry',
            template_name='Ordinary Lab/entry', created_by=created_by,
            student_name='team-a', owner_group='team-a')


@pytest.fixture
def portal(app, tmp_path, monkeypatch):
    catalog_path = tmp_path / 'templates.yaml'
    monkeypatch.setattr('app.template_manager.TEMPLATES_FILE', str(catalog_path))
    fake = FakeProxmox([{'vmid': TEMPLATE_VMID, 'name': 'lab-template',
                         'node': 'node1', 'template': 1}])
    register_backend_factory('proxmox', lambda: ProxmoxBackend(client=fake))
    monkeypatch.setattr('app.proxmox_service.ProxmoxAPI', lambda *args, **kwargs: fake)
    portal = Portal(app, fake, catalog_path)
    portal.set_catalog(DEFAULT_CATALOG)
    with app.app_context():
        users = {
            'admin': User(login_id='admin', is_admin=True,
                          entry_vlan_tag=103, internal_vlan_tag=203),
            'member': User(login_id='member', entry_vlan_tag=101,
                           internal_vlan_tag=201),
            'outsider': User(login_id='outsider', entry_vlan_tag=102,
                             internal_vlan_tag=202),
            'loner': User(login_id='loner', entry_vlan_tag=104,
                          internal_vlan_tag=204),
        }
        for user in users.values():
            user.set_password('Correct-Horse-9')
            user.session_version = 1
        groups = {
            'team-a': StudentGroup(name='team-a', display_name='Team A',
                                   entry_vlan_tag=300, internal_vlan_tag=400),
            'team-b': StudentGroup(name='team-b', display_name='Team B',
                                   entry_vlan_tag=301, internal_vlan_tag=401),
        }
        db.session.add_all(list(users.values()) + list(groups.values()))
        db.session.commit()
        db.session.add_all([
            StudentGroupMember(group_id=groups['team-a'].id, user_id=users['member'].id),
            StudentGroupMember(group_id=groups['team-b'].id, user_id=users['outsider'].id),
        ])
        db.session.commit()
        # The operator's policy run verified both groups' internal networks.
        record_verified_protection([400, 401])
        portal.ids = {name: row.id for name, row in {**users, **groups}.items()}
    return portal


def _post(client, url, **form):
    response = client.post(url, data=form)
    return response.status_code, (response.get_json(silent=True) or {})


def _lifecycle_form(portal, login, lab='Staff Lab'):
    form = {'deployment_group': lab, 'deployment_scope': 'group',
            'group_id': str(portal.ids['team-a'])}
    if login == 'admin':
        form['student_name'] = 'team-a'
    return form


def _template_names(client):
    body = client.get('/templates').get_json()
    return {group['display_name'] for group in body['deployment_groups']}


def _listed_cards(client):
    body = client.get('/list').get_json()
    return [card for student in body.get('students', [])
            for card in student['deployment_groups']]


def _listed_vmids(client):
    return {vm['vmid'] for card in _listed_cards(client) for vm in card['vms']}


# --- the contract ------------------------------------------------------------

# Catches a student seeing a staff-only lab on the launch page.
def test_listing_hides_admin_only_from_grouped_student(portal):
    assert _template_names(portal.client('member')) == {'Ordinary Lab', 'Solo Lab'}


# Catches the admin losing the lab they must deploy.
def test_listing_shows_admin_only_to_admin(portal):
    assert _template_names(portal.client('admin')) == {
        'Ordinary Lab', 'Staff Lab', 'Solo Lab'}


VLANS_NOT_ASSIGNED = 'VLANs not assigned. Please contact an administrator.'


def _clear_vlans(portal, login=None, group=None):
    with portal.app.app_context():
        if login is not None:
            row = db.session.get(User, portal.ids[login])
        else:
            row = db.session.get(StudentGroup, portal.ids[group])
        row.entry_vlan_tag = None
        row.internal_vlan_tag = None
        db.session.commit()


# Catches a group deploy requiring the admin's own VLAN pair, which it never
# uses: the seeded admin and any non-roster staff account have none, and
# could deploy no staff-only lab at all.
@pytest.mark.parametrize('lab', ['Staff Lab', 'Ordinary Lab'])
def test_admin_without_a_vlan_pair_deploys_onto_a_group(portal, lab):
    _clear_vlans(portal, login='admin')
    status, body = _post(portal.client('admin'), '/create',
                         deployment_group=lab, group_slug='team-a')
    assert status == 200 and body['success'] is True, body
    with portal.app.app_context():
        [record] = VMRecord.query.all()
        assert record.owner_group_id == portal.ids['team-a']
        vmid = record.vmid
    assert 'tag=300' in portal.fake.guests[vmid]['config']['net0']


# Catches an individual deploy, which lands on the requester's own pair,
# going ahead without one.
def test_admin_without_a_vlan_pair_cannot_deploy_an_individual_lab(portal):
    _clear_vlans(portal, login='admin')
    status, body = _post(portal.client('admin'), '/create', deployment_group='Solo Lab')
    assert (status, body) == (409, {'success': False, 'error': VLANS_NOT_ASSIGNED})
    assert portal.clones() == []


# Catches the relaxed check reaching students: a member without a pair is
# still refused, in group mode as in individual mode.
@pytest.mark.parametrize('lab', ['Ordinary Lab', 'Solo Lab'])
def test_student_without_a_vlan_pair_is_still_refused(portal, lab):
    _clear_vlans(portal, login='member')
    status, body = _post(portal.client('member'), '/create', deployment_group=lab)
    assert (status, body) == (409, {'success': False, 'error': VLANS_NOT_ASSIGNED})
    assert portal.clones() == []


# Catches a group deploy going ahead on a group with no VLAN pair.
def test_group_without_a_vlan_pair_is_refused(portal):
    _clear_vlans(portal, group='team-a')
    status, body = _post(portal.client('admin'), '/create',
                         deployment_group='Staff Lab', group_slug='team-a')
    assert status == 409 and body['success'] is False
    assert "Group 'team-a' has no VLAN pair" in body['error']
    assert portal.clones() == []


# Catches a member deploying a staff-only lab while their group slot is empty.
def test_student_create_denied_with_empty_slot(portal):
    status, body = _post(portal.client('member'), '/create',
                         deployment_group='Staff Lab')
    assert (status, body) == (403, {'success': False, 'error': NOT_AVAILABLE})
    assert portal.clones() == []
    with portal.app.app_context():
        assert VMRecord.query.count() == 0


# Catches the refusal depending on group mode: a mis-set catalog entry is
# still refused to every student before anything else is decided.
@pytest.mark.parametrize('login', ['member', 'loner'])
def test_student_create_denied_individual_mode_too(portal, login):
    individual = staff_lab()
    individual['group_mode'] = False
    portal.set_catalog(catalog(individual))
    status, body = _post(portal.client(login), '/create',
                         deployment_group='Staff Lab')
    assert (status, body) == (403, {'success': False, 'error': NOT_AVAILABLE})
    assert portal.clones() == []


# Catches the admin's deploy landing on the admin's own VLANs, without the
# durable bit, or with a second NIC the lab does not want.
def test_admin_create_lands_on_named_group(portal):
    status, body = _post(portal.client('admin'), '/create',
                         deployment_group='Staff Lab', group_slug='team-a')
    assert status == 200 and body['success'] is True, body
    with portal.app.app_context():
        [record] = VMRecord.query.all()
        assert record.owner_group_id == portal.ids['team-a']
        assert record.staff_managed is True
        assert record.created_by_user_id == portal.ids['admin']
        assert record.vm_name == 'group-team-a-target'
        vmid = record.vmid
    config = portal.fake.guests[vmid]['config']
    assert 'tag=300' in config['net0']
    assert 'net1' not in config


# Catches a member extending or destroying the lab staff deployed for them.
def test_member_cannot_destroy_or_extend_admin_only(portal):
    vmid = portal.staff_record()
    before = portal.record(vmid)
    member = portal.client('member')
    for url in ('/extend', '/destroy'):
        status, body = _post(member, url, **_lifecycle_form(portal, 'member'))
        assert (status, body) == (403, {'success': False, 'error': STAFF_MANAGED})
    assert portal.record(vmid) == before
    assert vmid in portal.fake.guests
    assert portal.deletes() == []


# Catches the protection also locking out the staff who own the lab.
def test_admin_can_destroy_and_extend_admin_only(portal):
    vmid = portal.staff_record()
    before = portal.record(vmid)
    admin = portal.client('admin')
    status, body = _post(admin, '/extend', **_lifecycle_form(portal, 'admin'))
    assert body['success'] is True, body
    assert portal.record(vmid)['expires_at'] > before['expires_at']
    status, body = _post(admin, '/destroy', **_lifecycle_form(portal, 'admin'))
    assert body['success'] is True, body
    assert vmid not in portal.fake.guests


# Catches a quoted or numeric admin_only being read as true by one check and
# false by another: the catalog reports it, /create refuses it, and the
# listing hides it from students meanwhile.
@pytest.mark.parametrize('value', ['yes', 'true', 1, 0, None])
def test_admin_only_must_be_boolean(portal, value):
    lab = staff_lab()
    lab['admin_only'] = value
    config = catalog(lab)
    errors, _warnings = validate_template_config(config)
    assert any("'Staff Lab': admin_only must be true or false" in error
               for error in errors), errors
    portal.set_catalog(config)
    status, body = _post(portal.client('admin'), '/create',
                         deployment_group='Staff Lab', group_slug='team-a')
    assert body['success'] is False
    assert 'admin_only must be true or false' in body['error']
    status, body = _post(portal.client('member'), '/create',
                         deployment_group='Staff Lab')
    assert (status, body['success']) == (403, False)
    assert 'Staff Lab' not in _template_names(portal.client('member'))
    assert portal.clones() == []


# Catches a staff-managed lab using up the group's one ordinary lab slot.
@pytest.mark.parametrize('login', ['member', 'admin'])
def test_admin_only_vm_does_not_occupy_group_slot(portal, login):
    staff_vmid = portal.staff_record()
    before = portal.record(staff_vmid)
    form = {'deployment_group': 'Ordinary Lab'}
    if login == 'admin':
        form['group_slug'] = 'team-a'
    status, body = _post(portal.client(login), '/create', **form)
    assert body['success'] is True, body
    assert portal.record(staff_vmid) == before
    assert staff_vmid in portal.fake.guests
    with portal.app.app_context():
        ordinary = VMRecord.query.filter_by(template_name='Ordinary Lab/entry').one()
        assert ordinary.staff_managed is False
        assert ordinary.owner_group_id == portal.ids['team-a']


ORIGIN_TEMPLATE_KEYS = {'display_name', 'description', 'template_count',
                        'uptime_minutes', 'extend_time_minutes', 'group_mode',
                        'koth_mode', 'templates'}
ORIGIN_CARD_KEYS = {'group_name', 'deployment_scope', 'group_id', 'vm_count',
                    'created_at', 'expires_at', 'time_remaining_seconds', 'vms'}


ORIGIN_DETAIL_KEYS = {'vmid', 'name', 'type', 'node', 'backend', 'status',
                      'memory', 'cores', 'uptime', 'ip_addresses',
                      'database_info', 'expires_at', 'created_at',
                      'time_remaining_seconds', 'time_remaining'}
ORIGIN_RECORD_KEYS = {'id', 'vmid', 'vm_name', 'vm_type', 'node', 'backend',
                      'provider_id', 'deployment_id', 'network_slot',
                      'template_name', 'student_name', 'memory', 'cores',
                      'storage', 'ip_address', 'created_at', 'expires_at',
                      'is_entry_point', 'owner_group_id', 'destroyed',
                      'deletion_retry_count', 'deletion_last_attempt_at',
                      'deletion_alert_sent', 'destroyed_at'}


# Catches a failed deploy's cleanup row being reported as the owner's active
# deployment ("destroy it"), when only the expiry pass can remove it.
@pytest.mark.parametrize('lab,login,owner_group', [
    ('Ordinary Lab', 'member', 'team-a'),
    ('Solo Lab', 'member', None),
])
def test_failed_deploy_leftover_is_reported_as_cleanup(portal, lab, login, owner_group):
    portal.set_catalog(catalog(ordinary_lab(), solo_lab()))
    portal.add_record(vmid=870, vm_name='leftover',
                      template_name=f'failed-deploy-leftover/{lab}/srv',
                      created_by=login, student_name=owner_group or login,
                      owner_group=owner_group)
    status, body = _post(portal.client(login), '/create', deployment_group=lab)
    assert status == 409
    assert body['error'] == ('A machine from an earlier failed deploy is still being '
                             'cleaned up; try again in a few minutes')
    assert portal.clones() == []


# Catches a live deployment beside a leftover being reported as cleanup only.
def test_leftover_beside_a_live_deployment_keeps_the_slot_refusal(portal):
    portal.set_catalog(catalog(ordinary_lab(), solo_lab()))
    portal.ordinary_record()
    portal.add_record(vmid=870, vm_name='leftover',
                      template_name='failed-deploy-leftover/Ordinary Lab/srv',
                      created_by='member', student_name='team-a', owner_group='team-a')
    status, body = _post(portal.client('member'), '/create', deployment_group='Ordinary Lab')
    assert body == {'success': False, 'error': (
        "Your group already has an active deployment of 'Ordinary Lab'. "
        "Any member can destroy it.")}
    assert portal.clones() == []


# Catches the feature changing anything for a catalog that never uses it:
# payload shapes, the slot rule and its wording, detail, time remaining,
# extend and destroy.
def test_existing_groups_unchanged(portal):
    portal.set_catalog(catalog(ordinary_lab(), solo_lab()))
    member = portal.client('member')
    listing = member.get('/templates').get_json()
    assert {group['display_name'] for group in listing['deployment_groups']} == {
        'Ordinary Lab', 'Solo Lab'}
    assert all(set(group) == ORIGIN_TEMPLATE_KEYS
               for group in listing['deployment_groups'])

    status, body = _post(member, '/create', deployment_group='Ordinary Lab')
    assert body['success'] is True, body
    status, body = _post(member, '/create', deployment_group='Ordinary Lab')
    assert body == {'success': False, 'error': (
        "Your group already has an active deployment of 'Ordinary Lab'. "
        "Any member can destroy it.")}

    [card] = _listed_cards(member)
    assert set(card) == ORIGIN_CARD_KEYS
    vms = member.get('/api/vms').get_json()['vms']
    assert len(vms) == 1 and set(vms[0]) == ORIGIN_RECORD_KEYS
    vmid = vms[0]['vmid']

    detail = member.get(f'/api/vms/{vmid}')
    assert detail.status_code == 200
    assert set(detail.get_json()['vm']) == ORIGIN_DETAIL_KEYS
    assert set(detail.get_json()['vm']['database_info']) == ORIGIN_RECORD_KEYS
    remaining = member.get(f'/time-remaining?vm_id={vmid}')
    assert remaining.status_code == 200
    assert set(remaining.get_json()) == {
        'success', 'vm_id', 'time_remaining', 'seconds_remaining', 'expires_at'}

    group_form = {'deployment_group': 'Ordinary Lab', 'deployment_scope': 'group',
                  'group_id': str(portal.ids['team-a'])}
    before = portal.record(vmid)['expires_at']
    status, body = _post(member, '/extend', **group_form)
    assert status == 200 and body['success'] is True, body
    assert set(body) == {'success', 'output', 'extended_count', 'new_expiration'}
    assert portal.record(vmid)['expires_at'] == before + timedelta(minutes=30)

    status, body = _post(member, '/destroy', **group_form)
    assert status == 200 and body['success'] is True, body
    with portal.app.app_context():
        assert VMRecord.query.filter_by(destroyed=False).count() == 0


# Catches the member's dashboard offering Extend and Destroy on a staff lab,
# or the admin's dashboard losing them.
def test_member_sees_admin_only_vm_read_only(portal):
    portal.staff_record()
    portal.ordinary_record()
    cards = {card['group_name']: card for card in _listed_cards(portal.client('member'))}
    assert cards['Staff Lab']['read_only'] is True
    assert 'read_only' not in cards['Ordinary Lab']
    for card in _listed_cards(portal.client('admin')):
        assert 'read_only' not in card


# --- load rules ----------------------------------------------------------------

def _errors(config):
    return validate_template_config(config)[0]


# Catches an individual-mode staff lab landing on the deploying admin's VLANs,
# including through a quoted or numeric group_mode.
@pytest.mark.parametrize('group_mode', [False, 'true', 1])
def test_admin_only_requires_group_mode(portal, group_mode):
    lab = staff_lab()
    lab['group_mode'] = group_mode
    assert any("'Staff Lab': admin_only: true requires group_mode: true" in error
               for error in _errors(catalog(lab)))
    portal.set_catalog(catalog(lab))
    status, body = _post(portal.client('admin'), '/create',
                         deployment_group='Staff Lab')
    assert body['success'] is False
    assert 'requires group_mode: true' in body['error']
    assert portal.clones() == []


# Catches a staff lab becoming a KOTH arena, which publishes its boxes to players.
def test_admin_only_with_koth_mode_refused():
    errors = _errors(catalog(staff_lab(koth_mode=True)))
    assert any("'Staff Lab': admin_only cannot be combined with koth_mode" in error
               for error in errors), errors


# Catches a display name the record's '<lab>/<machine>' split would cut.
def test_admin_only_display_name_with_slash_refused():
    errors = _errors(catalog(staff_lab(name='Staff/Lab')))
    assert any("'Staff/Lab': the display name of an admin_only group cannot "
               "contain '/'" in error for error in errors), errors


# Catches two group labs deploying the same guest names into one group.
def test_admin_only_machine_names_must_not_overlap_other_group_labs(portal):
    overlapping = staff_lab(machines=[machine('Entry', entry_point=True)])
    config = catalog(ordinary_lab(), overlapping, solo_lab(
        machines=[machine('entry', entry_point=True)]))
    errors = _errors(config)
    overlap = [error for error in errors if 'machine name' in error]
    assert overlap == [
        "deployment_group 'Staff Lab': machine name(s) entry are also used by "
        "group-mode group 'Ordinary Lab'"], errors
    # A different lab's machine names are fine.
    assert not [error for error in _errors(catalog(ordinary_lab(), staff_lab()))
                if 'machine name' in error]
    portal.set_catalog(config)
    status, body = _post(portal.client('admin'), '/create',
                         deployment_group='Staff Lab', group_slug='team-a')
    assert body['success'] is False and 'machine name(s) entry' in body['error']
    assert portal.clones() == []


# Catches the check reading a name that Proxmox clones do not get.
def test_machine_name_overlap_uses_the_name_the_guest_gets():
    def overlaps(ordinary, staff, **group):
        config = catalog(
            dict(ordinary_lab(machines=[ordinary]), **group),
            dict(staff_lab(machines=[staff]), **group))
        return [error for error in _errors(config) if 'machine name(s) entry' in error]

    entry = machine('entry', entry_point=True)
    renamed = dict(machine('box', entry_point=True), proxmox={'name': 'Entry'})
    away = dict(machine('entry', entry_point=True), proxmox={'name': 'box'})

    assert overlaps(entry, renamed)
    assert not overlaps(entry, away)
    # A cloud machine ignores the proxmox block and keeps its own name.
    assert not overlaps(entry, renamed, backend='aws')
    assert overlaps(entry, away, backend='aws')


# --- the durable bit -----------------------------------------------------------

# Catches the protection following the catalog: renaming the lab, clearing
# admin_only or deleting the lab must not hand a live staff lab to members.
def test_record_flag_survives_catalog_rename_and_removal(portal):
    vmid = portal.staff_record()
    before = portal.record(vmid)
    cleared = staff_lab()
    del cleared['admin_only']
    for config in (catalog(ordinary_lab(), staff_lab(name='Renamed Staff Lab')),
                   catalog(ordinary_lab(), cleared),
                   catalog(ordinary_lab())):
        portal.set_catalog(config)
        member = portal.client('member')
        for url in ('/extend', '/destroy'):
            status, body = _post(member, url, **_lifecycle_form(portal, 'member'))
            assert (status, body) == (403, {'success': False, 'error': STAFF_MANAGED})
    assert portal.record(vmid) == before
    assert vmid in portal.fake.guests


# --- the access matrix ---------------------------------------------------------

USERS = ('anonymous', 'loner', 'member', 'outsider', 'admin')
ROUTES = ('/templates', '/list', '/api/vms', '/api/vms/<id>', '/time-remaining',
          '/create', '/extend', '/destroy')
LABS = {'ordinary': ('Ordinary Lab', 801), 'staff': ('Staff Lab', 802)}
NO_VMS = 'No VMs found in deployment group'


def _expected(login, kind, route):
    """(status, outcome) each user must get from each route.

    Listings answer whether the lab is shown; /create names what it deployed
    (the owning group and the staff bit) or the error; Extend and Destroy
    answer True or the error.
    """
    staff = kind == 'staff'
    viewer = login in ('member', 'admin')
    if login == 'anonymous':
        # Both labs are group-mode, so anonymous visitors, who are in no
        # group, see neither.
        return (200, False) if route == '/templates' else (401, None)
    if route == '/templates':
        # A group-mode lab is listed to students in a group, and a staff lab
        # to admins only.
        return 200, (login == 'admin' if staff else login != 'loner')
    if route in ('/list', '/api/vms'):
        return 200, viewer
    if route in ('/api/vms/<id>', '/time-remaining'):
        return (200 if viewer else 403), None
    if route == '/create':
        if (staff and login != 'admin') or login == 'loner':
            return 403, NOT_AVAILABLE
        group = 'team-b' if login == 'outsider' else 'team-a'
        return 200, ('deployed', group, staff)
    if not viewer:
        return 200, NO_VMS
    if staff and login != 'admin':
        return 403, STAFF_MANAGED
    return 200, True


def _route_result(portal, login, route, lab, vmid):
    client = portal.client(None if login == 'anonymous' else login)
    if route == '/templates':
        response = client.get('/templates')
        return response.status_code, lab in _template_names(client)
    if route == '/list':
        response = client.get('/list')
        return response.status_code, vmid in _listed_vmids(client)
    if route == '/api/vms':
        response = client.get('/api/vms')
        if response.status_code != 200:
            return response.status_code, None
        return 200, vmid in {vm['vmid'] for vm in response.get_json()['vms']}
    if route == '/api/vms/<id>':
        return client.get(f'/api/vms/{vmid}').status_code, None
    if route == '/time-remaining':
        return client.get(f'/time-remaining?vm_id={vmid}').status_code, None
    if route == '/create':
        form = {'deployment_group': lab}
        if login == 'admin':
            form['group_slug'] = 'team-a'
        status, body = _post(client, '/create', **form)
        if body.get('success') is not True:
            return status, body.get('error')
        with portal.app.app_context():
            [record] = VMRecord.query.filter(
                VMRecord.template_name.like(f'{lab}/%')).all()
            group = db.session.get(StudentGroup, record.owner_group_id)
            return status, ('deployed', group.name, record.staff_managed)
    before = portal.record(vmid)
    status, body = _post(client, route, **_lifecycle_form(portal, login, lab))
    if body.get('success') is True:
        return status, True
    assert portal.record(vmid) == before
    return status, body.get('error')


# Catches any route granting a staff lab to a non-admin, or any route
# changing who may see or act on an ordinary group lab. /create runs with
# every slot empty, so a positive case must actually deploy.
@pytest.mark.parametrize('route', ROUTES)
@pytest.mark.parametrize('kind', list(LABS))
@pytest.mark.parametrize('login', USERS)
def test_access_matrix(portal, login, kind, route):
    if route != '/create':
        portal.ordinary_record()
        portal.staff_record()
    lab, vmid = LABS[kind]
    status, outcome = _route_result(portal, login, route, lab, vmid)
    expected_status, expected_outcome = _expected(login, kind, route)
    assert status == expected_status, (status, outcome)
    if isinstance(expected_outcome, str) and isinstance(outcome, str):
        assert expected_outcome in outcome
    elif expected_outcome is not None:
        assert outcome == expected_outcome
    if route == '/create' and not isinstance(expected_outcome, tuple):
        assert portal.clones() == []


# Catches /list and /api/vms showing a group's lab to a student who left the
# group, through the record's creator column.
def test_former_member_no_longer_lists_group_vm(portal):
    vmid = portal.ordinary_record(created_by='member')
    member = portal.client('member')
    assert vmid in _listed_vmids(member)
    with portal.app.app_context():
        StudentGroupMember.query.filter_by(user_id=portal.ids['member']).delete()
        db.session.commit()
    assert vmid not in _listed_vmids(member)
    for active in ('true', 'false'):
        vms = member.get(f'/api/vms?active={active}').get_json()['vms']
        assert vmid not in {vm['vmid'] for vm in vms}
    assert member.get(f'/api/vms/{vmid}').status_code == 403


# --- KoTH never runs a staff lab -----------------------------------------------

def _koth_game(portal, *, name, status, is_active=False, group='Arena'):
    with portal.app.app_context():
        game = KothGame(name=name, deployment_group_name=group,
                        entry_vlan_tag=560, internal_vlan_tag=561,
                        status=status, is_active=is_active)
        db.session.add(game)
        db.session.commit()
        return game.id


# Catches a KOTH game publishing a staff lab's name and boxes to its players,
# also when the catalog left the value empty.
@pytest.mark.parametrize('value', [True, None])
def test_create_game_refuses_admin_only_group(portal, value):
    portal.set_catalog(catalog(ordinary_lab(), staff_lab(admin_only=value), solo_lab()))
    ended = _koth_game(portal, name='old', status='ended', group='Old Arena')
    response = portal.client('admin').post('/koth/api/games', json={
        'name': 'g', 'deployment_group_name': 'Staff Lab',
        'entry_vlan_tag': 550, 'internal_vlan_tag': 551,
        'team_group_ids': [portal.ids['team-a']],
    })
    assert response.status_code == 400
    assert 'staff' in response.get_json()['error']
    with portal.app.app_context():
        # Nothing written: no new game, and the ended one is not wiped.
        assert [game.id for game in KothGame.query.all()] == [ended]


# Catches a game whose lab was later made staff-only being deployed or
# redeployed, or losing its state on the way to the refusal.
def test_deploy_and_redeploy_refuse_group_made_admin_only(portal):
    arena = {'display_name': 'Arena', 'enabled': True, 'koth_mode': True,
             'group_mode': True, 'admin_only': True,
             'templates': [machine('hill', entry_point=True)]}
    portal.set_catalog(catalog(arena))
    admin = portal.client('admin')

    draft = _koth_game(portal, name='draft', status='draft')
    response = admin.post(f'/koth/api/games/{draft}/deploy')
    assert response.status_code == 400, response.data
    assert 'staff' in response.get_json()['error']

    active = _koth_game(portal, name='live', status='active', is_active=True)
    portal.add_record(vmid=850, vm_name=f'koth-{active}-hill',
                      template_name='Arena/hill', created_by='admin',
                      student_name=str(active))
    with portal.app.app_context():
        record = VMRecord.query.filter_by(vmid=850).one()
        record.koth_game_id = active
        db.session.add(KothBox(game_id=active, vm_record_id=record.id,
                               name='hill', ips=['10.0.0.5']))
        db.session.commit()
    response = admin.post(f'/koth/api/games/{active}/redeploy')
    assert response.status_code == 400, response.data

    with portal.app.app_context():
        assert db.session.get(KothGame, draft).status == 'draft'
        assert db.session.get(KothGame, active).status == 'active'
        [box] = KothBox.query.filter_by(game_id=active).all()
        assert (box.name, box.ips) == ('hill', ['10.0.0.5'])
    assert 850 in portal.fake.guests
    assert portal.clones() == [] and portal.deletes() == []


# Catches the player page naming a staff lab after its game was refused.
def test_player_state_never_names_a_refused_group(portal):
    portal.client('admin').post('/koth/api/games', json={
        'name': 'g', 'deployment_group_name': 'Staff Lab',
        'entry_vlan_tag': 550, 'internal_vlan_tag': 551,
        'team_group_ids': [portal.ids['team-a']],
    })
    response = portal.client('member').get('/koth/api/state')
    assert response.status_code == 204
    assert b'Staff Lab' not in response.data


# --- identity: preflight acts only on what this lab provably owns ---------------

def _preflight(portal, templates, *, lab, owner='team-a', staff_managed=False):
    with portal.app.app_context():
        group_id = portal.ids[owner] if owner.startswith('team-') else None
        return vm_creation._preflight_deployment_group(
            templates, owning_identifier=owner, owner_group_id=group_id,
            deployment_group_name=lab, staff_managed=staff_managed)


# Catches a member's ordinary deploy treating a staff lab's guest as its own
# straggler and destroying it, whether it shadows all or part of the lab.
@pytest.mark.parametrize('machines', [
    [machine('entry', entry_point=True)],
    [machine('entry', entry_point=True), machine('web')],
], ids=['full', 'partial'])
def test_preflight_conflict_never_destroys_other_lab(portal, machines):
    portal.set_catalog(catalog(ordinary_lab(machines=machines), staff_lab()))
    vmid = portal.add_record(
        vmid=802, vm_name='group-team-a-entry', template_name='Staff Lab/entry',
        created_by='admin', student_name='team-a', owner_group='team-a',
        staff_managed=True)
    before = portal.record(vmid)
    status, body = _post(portal.client('member'), '/create',
                         deployment_group='Ordinary Lab')
    assert (status, body) == (409, {'success': False, 'error': (
        'Another lab already uses the machine name group-team-a-entry; '
        'nothing was changed')})
    assert portal.record(vmid) == before
    assert vmid in portal.fake.guests
    assert portal.clones() == [] and portal.deletes() == []
    with portal.app.app_context():
        assert VMRecord.query.count() == 1


# Catches "already deployed" being answered for guests another lab owns.
def test_noop_requires_records_of_this_lab(portal):
    entry = [machine('entry', entry_point=True)]
    portal.add_record(vmid=810, vm_name='group-team-a-entry',
                      template_name='Other Lab/entry', created_by='member',
                      student_name='team-a', owner_group='team-a')
    status, existing = _preflight(portal, entry, lab='Ordinary Lab')
    assert status == 'conflict' and [vm['vmid'] for vm in existing] == [810]

    # The same guest tracked by this lab is the idempotent no-op.
    with portal.app.app_context():
        record = VMRecord.query.filter_by(vmid=810).one()
        record.template_name = 'Ordinary Lab/entry'
        db.session.commit()
    status, existing = _preflight(portal, entry, lab='Ordinary Lab')
    assert status == 'already_deployed' and [vm['vmid'] for vm in existing] == [810]
    # ...but not for a staff deploy of the same name, nor another owner.
    assert _preflight(portal, entry, lab='Ordinary Lab', staff_managed=True)[0] == 'conflict'

    # Through the route: an admin's repeat of their own lab is a no-op, and
    # the same names held by another lab are refused untouched.
    portal.add_record(vmid=811, vm_name='student-admin-box',
                      template_name='Solo Lab/box', created_by='admin',
                      student_name='admin')
    admin = portal.client('admin')
    status, body = _post(admin, '/create', deployment_group='Solo Lab')
    assert body['success'] is True and body['already_deployed'] is True, body
    with portal.app.app_context():
        VMRecord.query.filter_by(vmid=811).one().template_name = 'Other Solo/box'
        db.session.commit()
    status, body = _post(admin, '/create', deployment_group='Solo Lab')
    assert status == 409 and 'student-admin-box' in body['error'], body
    assert portal.clones() == [] and portal.deletes() == []


# Catches the partial path destroying a guest another lab tracks.
def test_partial_cleanup_destroys_only_untracked_or_same_lab(portal):
    machines = [machine('entry', entry_point=True), machine('web')]
    portal.leftover(820, 'group-team-a-entry')
    status, existing = _preflight(portal, machines, lab='Ordinary Lab')
    assert status == 'partial' and [vm['vmid'] for vm in existing] == [820]

    portal.add_record(vmid=821, vm_name='group-team-a-web',
                      template_name='Ordinary Lab/web', created_by='member',
                      student_name='team-a', owner_group='team-a')
    status, existing = _preflight(portal, machines, lab='Ordinary Lab')
    assert status == 'partial'
    assert sorted(vm['vmid'] for vm in existing) == [820, 821]

    with portal.app.app_context():
        VMRecord.query.filter_by(vmid=821).one().template_name = 'Other Lab/web'
        db.session.commit()
    status, existing = _preflight(portal, machines, lab='Ordinary Lab')
    assert status == 'conflict' and [vm['vmid'] for vm in existing] == [821]

    # A failed deploy's leftover of this lab is still this lab's.
    with portal.app.app_context():
        VMRecord.query.filter_by(vmid=821).one().template_name = (
            'failed-deploy-leftover/Ordinary Lab/web')
        db.session.commit()
    status, existing = _preflight(portal, machines, lab='Ordinary Lab')
    assert status == 'partial'


CLOUD_SOLO = {'display_name': 'Cloud Solo', 'enabled': True, 'backend': 'aws',
              'uptime_minutes': 60,
              'templates': [
                  {'name': 'vm', 'entry_point': True,
                   'aws': {'image_id': 'ami-placeholder',
                           'instance_type': 't3.micro', 'disk_gb': 20}},
                  {'name': 'vm2',
                   'aws': {'image_id': 'ami-placeholder',
                           'instance_type': 't3.micro', 'disk_gb': 20}}]}


# Catches the partial cleanup dropping the provider identity the inventory
# returned, so a cloud straggler is destroyed by guesswork or not at all.
def test_cleanup_payload_keeps_provider_identity(portal, monkeypatch):
    portal.set_catalog(catalog(CLOUD_SOLO))
    payloads = []
    real_cleanup = vm_creation.cleanup_vms

    def recording_cleanup(vm_list, **checks):
        payloads.append([dict(vm) for vm in vm_list])
        return real_cleanup(vm_list, **checks)

    monkeypatch.setattr(vm_creation, 'cleanup_vms', recording_cleanup)
    with registered_fake_backend('aws') as fake:
        fake.ensure_slot(104)
        fake.create(VMSpec(
            vmid=900, vm_name='student-loner-vm', display_name='vm',
            backend='aws', template=dict(CLOUD_SOLO['templates'][0]['aws']),
            memory_mb=1024, cores=1, storage_gb=20, is_entry_point=True,
            entry_slot=104, internal_slot=204,
            expires_at=datetime.now() + timedelta(hours=1),
            deployment_id='b' * 32, owner='loner'),
            'memory-zone', heartbeat=lambda: None)
        assert vm_creation.named_instances(fake, 'student-loner-') == [{
            'vmid': 900, 'node': 'memory-zone', 'vm_type': 'aws',
            'name': 'student-loner-vm', 'provider_id': 'provider-900',
            'network_slot': 104, 'deployment_id': 'b' * 32}]
        register_backend_factory('proxmox', lambda: ProxmoxBackend(client=portal.fake))
        status, body = _post(portal.client('loner'), '/create',
                             deployment_group='Cloud Solo')
    assert body['success'] is True, body
    [preflight_payload] = [payload for payload in payloads
                           if any(vm['vmid'] == 900 for vm in payload)]
    [straggler] = preflight_payload
    assert (straggler['provider_id'], straggler['network_slot'],
            straggler['deployment_id']) == ('provider-900', 104, 'b' * 32)
    assert 900 in fake.destroyed


# --- fresh decisions under the deploy lock -------------------------------------

def _lock_with(monkeypatch, before_acquire):
    real = vm_creation._acquire_deploy_lock

    def acquire(prefix):
        before_acquire()
        return real(prefix)

    monkeypatch.setattr(vm_creation, '_acquire_deploy_lock', acquire)


# Catches a slot decided from rows read before the lock: a competitor that
# committed while this request waited must be seen.
def test_slot_checks_run_after_lock_on_fresh_rows(portal, monkeypatch):
    def competitor_commits():
        now = datetime.now()
        with db.engine.begin() as conn:
            conn.execute(VMRecord.__table__.insert().values(
                vmid=870, vm_name='group-team-a-entry', vm_type='qemu',
                node='node1', template_name='Ordinary Lab/entry',
                student_name='team-a', created_by_user_id=portal.ids['outsider'],
                owner_group_id=portal.ids['team-a'], created_at=now,
                expires_at=now + timedelta(hours=1), destroyed=False,
                is_entry_point=True, backend='proxmox', staff_managed=False,
                deletion_retry_count=0, deletion_alert_sent=False))

    _lock_with(monkeypatch, competitor_commits)
    status, body = _post(portal.client('member'), '/create',
                         deployment_group='Ordinary Lab')
    assert body['success'] is False
    assert 'already has an active deployment' in body['error']
    assert portal.clones() == []
    with portal.app.app_context():
        assert [record.vmid for record in VMRecord.query.all()] == [870]


# Catches a deploy landing on the group a student just left.
def test_membership_change_before_lock_answers_409(portal, monkeypatch):
    def moved_to_team_b():
        with db.engine.begin() as conn:
            conn.execute(update(StudentGroupMember.__table__)
                         .where(StudentGroupMember.__table__.c.user_id == portal.ids['member'])
                         .values(group_id=portal.ids['team-b']))

    _lock_with(monkeypatch, moved_to_team_b)
    status, body = _post(portal.client('member'), '/create',
                         deployment_group='Ordinary Lab')
    assert (status, body) == (409, {'success': False, 'error': GROUP_CHANGED})
    assert portal.clones() == []


# Catches two staff launches of one lab for one group both deploying.
def test_concurrent_admin_only_launches_one_wins(portal):
    cloning = threading.Event()
    release = threading.Event()

    def hold_first_clone(_newid):
        cloning.set()
        assert release.wait(10)

    portal.fake.before_clone = hold_first_clone
    form = {'deployment_group': 'Staff Lab', 'group_slug': 'team-a'}
    results = {}

    def first():
        results['first'] = _post(portal.client('admin'), '/create', **form)

    worker = threading.Thread(target=first)
    worker.start()
    try:
        assert cloning.wait(10)
        status, body = _post(portal.client('admin'), '/create', **form)
        assert status == 409 and body['success'] is False, body
    finally:
        release.set()
        worker.join(10)
    assert results['first'][1]['success'] is True, results
    status, body = _post(portal.client('admin'), '/create', **form)
    assert body['success'] is False
    assert 'already has an active staff-managed deployment' in body['error']
    with portal.app.app_context():
        assert VMRecord.query.filter_by(staff_managed=True, destroyed=False).count() == 1
    assert len(portal.clones()) == 1


# Catches the catalog helper and the listing disagreeing on which labs are
# staff-only.
def test_admin_only_group_names_fail_closed():
    from app.template_manager import admin_only_group_names

    config = catalog(ordinary_lab(), staff_lab(),
                     dict(staff_lab(name='Quoted'), admin_only='false'),
                     dict(ordinary_lab(name='Off'), admin_only=False))
    assert admin_only_group_names(config) == frozenset({'Staff Lab', 'Quoted'})


# Catches KOTH game creation answering 500 to a malformed body now that it
# reads the catalog.
@pytest.mark.parametrize('body', [
    [],
    {'name': 5, 'deployment_group_name': 'Arena'},
    {'name': 'g', 'deployment_group_name': ['Arena']},
    {'name': 'g', 'deployment_group_name': 'Arena', 'entry_vlan_tag': 550,
     'internal_vlan_tag': 551, 'team_group_ids': 3},
], ids=['list', 'numeric-name', 'list-group', 'scalar-teams'])
def test_create_game_rejects_malformed_body(portal, body):
    response = portal.client('admin').post('/koth/api/games', json=body)
    assert response.status_code == 400, response.data
    with portal.app.app_context():
        assert KothGame.query.count() == 0


# --- cleanup acts only on what this deploy provably owns -----------------------

# Catches a deploy going ahead when the inventory cannot be read: a guest of
# another lab with one of its names would only surface in its failure cleanup.
def test_preflight_refuses_when_inventory_unreadable(portal):
    portal.fake.cluster_error = RuntimeError('cluster unreachable')
    status, body = _post(portal.client('member'), '/create',
                         deployment_group='Ordinary Lab')
    assert status == 503 and body['success'] is False, body
    assert 'nothing was changed' in body['error']
    portal.fake.cluster_error = None
    assert portal.clones() == [] and portal.deletes() == []
    with portal.app.app_context():
        assert VMRecord.query.count() == 0


def _sweep(portal, *vmids):
    """Clean up after a failed launch that asked for these machines."""
    with portal.app.app_context():
        return vm_creation._cleanup_with_sweep([{
            'vmid': vmid, 'vm_name': 'group-team-a-entry', 'vm_type': 'qemu', 'node': 'node1',
            'deployment_id': 'a' * 32} for vmid in vmids], deployment_id='a' * 32)


# Catches a failed deploy's cleanup taking a guest that is not provably its own.
def test_failure_cleanup_never_takes_another_deployments_guest(portal):
    staff_vmid = portal.add_record(
        vmid=802, vm_name='group-team-a-entry', template_name='Staff Lab/entry',
        created_by='admin', student_name='team-a', owner_group='team-a',
        staff_managed=True)
    before = portal.record(staff_vmid)
    own = f"{MADE_HERE}\nDeployment: {'a' * 32}"
    for vmid, notes in ((803, f'{own} g1'), (804, MADE_HERE), (805, f'{own} g0'), (806, own)):
        portal.fake.add_guest(vmid, 'group-team-a-entry', node='node1', description=notes)
        portal.fake.guests[vmid]['config']['vmgenid'] = 'g1'
    # 806 is a clone that was cut off before its generation was noted.
    assert _sweep(portal, 802, 803, 804, 805, 806) == {803, 806}
    assert portal.record(staff_vmid) == before
    assert {staff_vmid, 804, 805} <= set(portal.fake.guests)
    assert not {803, 806} & set(portal.fake.guests)


# Catches a failed deploy rewriting another deployment's live record into a
# promptly-expiring ordinary leftover.
def test_failed_deploy_never_rewrites_another_deployments_record(portal):
    staff_vmid = portal.staff_record()
    before = portal.record(staff_vmid)
    with portal.app.app_context():
        vm_creation._persist_failed_deploy_leftovers(
            [{'vmid': staff_vmid, 'node': 'node1', 'vm_type': 'qemu',
              'vm_name': 'group-team-a-target', 'vm_display_name': 'target'}],
            set(), deployment_group_name='Ordinary Lab',
            owning_identifier='team-a', user_id=portal.ids['member'],
            owner_group_id=portal.ids['team-a'], deployment_id='a' * 32)
        record = VMRecord.query.filter_by(vmid=staff_vmid).one()
        assert record.template_name == 'Staff Lab/target'
    assert portal.record(staff_vmid) == before


# Catches cleanup trusting the pre-flight's view: a record another deploy
# committed for the guest before its lifecycle lock makes it that deploy's.
def test_cleanup_revalidates_identity_under_lock(portal, monkeypatch):
    two_machines = [machine('entry', entry_point=True), machine('web')]
    portal.set_catalog(catalog(ordinary_lab(machines=two_machines)))
    portal.survivor(830, 'group-team-a-entry')
    real_lock = vm_creation.vm_lifecycle_lock

    @contextmanager
    def lock_after_competitor(vmid):
        if vmid == 830:
            now = datetime.now()
            with db.engine.begin() as conn:
                conn.execute(VMRecord.__table__.insert().values(
                    vmid=830, vm_name='group-team-a-entry', vm_type='qemu',
                    node='node1', template_name='Staff Lab/entry',
                    student_name='team-a', created_by_user_id=portal.ids['admin'],
                    owner_group_id=portal.ids['team-a'], created_at=now,
                    expires_at=now + timedelta(hours=1), destroyed=False,
                    is_entry_point=True, backend='proxmox', staff_managed=True,
                    deletion_retry_count=0, deletion_alert_sent=False))
        with real_lock(vmid):
            yield

    monkeypatch.setattr(vm_creation, 'vm_lifecycle_lock', lock_after_competitor)
    status, body = _post(portal.client('member'), '/create',
                         deployment_group='Ordinary Lab')
    assert (status, body) == (409, {'success': False, 'error': (
        'Another lab already uses the machine name group-team-a-entry; '
        'it was left untouched')})
    assert 830 in portal.fake.guests
    assert portal.clones() == [] and portal.deletes() == []
    assert portal.record(830)['staff_managed'] is True


def _write_survivor(path, **fields):
    entry = {'vmid': 840, 'node': 'node1', 'vm_name': 'group-team-a-entry',
             'vm_type': 'qemu', 'backend': 'proxmox', 'student_name': 'team-a',
             'reason': 'tracking commit failed', **fields}
    with open(path, 'w', encoding='utf-8') as handle:
        handle.write(json.dumps(entry) + '\n')


# Catches a guest waiting in the failed-deploy fallback file being treated as
# untracked: another lab's survivor is a conflict, the same lab's a straggler.
@pytest.mark.parametrize('suffix', ['', '.importing'])
def test_pending_survivor_entry_is_ownership_evidence(portal, suffix):
    path = os.environ['UNTRACKED_SURVIVORS_FILE'] + suffix
    portal.fake.add_guest(840, 'group-team-a-entry', node='node1',
                          description=f"{MADE_HERE}\nDeployment: {'a' * 32} g1")
    portal.fake.guests[840]['config']['vmgenid'] = 'g1'
    _write_survivor(path, template_name='failed-deploy-leftover/Staff Lab/entry',
                    owner_group_id=portal.ids['team-a'], staff_managed=True)
    member = portal.client('member')
    status, body = _post(member, '/create', deployment_group='Ordinary Lab')
    assert status == 409 and 'group-team-a-entry' in body['error'], body
    assert _sweep(portal, 840) == set()
    assert 840 in portal.fake.guests
    assert portal.clones() == [] and portal.deletes() == []

    _write_survivor(path, template_name='failed-deploy-leftover/Ordinary Lab/entry',
                    owner_group_id=portal.ids['team-a'], deployment_id='a' * 32)
    status, body = _post(member, '/create', deployment_group='Ordinary Lab')
    assert body['success'] is True, body
    assert 840 not in portal.fake.guests


# Catches survivor files the portal cannot read being taken as "no survivors".
def test_unreadable_survivor_files_fail_closed(portal):
    os.makedirs(os.environ['UNTRACKED_SURVIVORS_FILE'])
    portal.fake.add_guest(840, 'group-team-a-entry', node='node1')
    status, body = _post(portal.client('member'), '/create',
                         deployment_group='Ordinary Lab')
    assert status == 503 and 'nothing was changed' in body['error'], body
    assert _sweep(portal, 840) == set()
    assert 840 in portal.fake.guests
    assert portal.clones() == [] and portal.deletes() == []


# --- Extend and Destroy decide again under the lock ----------------------------

def _lifecycle_lock_after(monkeypatch, change):
    from app.routes import vm_lifecycle
    real_lock = vm_lifecycle.vm_lifecycle_lock

    @contextmanager
    def lock(vmid):
        with db.engine.begin() as conn:
            change(conn)
        with real_lock(vmid):
            yield

    monkeypatch.setattr(vm_lifecycle, 'vm_lifecycle_lock', lock)


# Catches an admin demoted while the request waited still changing a staff lab.
@pytest.mark.parametrize('url', ['/extend', '/destroy'])
def test_admin_demoted_while_waiting_for_lock_is_refused(portal, monkeypatch, url):
    vmid = portal.staff_record()
    before = portal.record(vmid)
    _lifecycle_lock_after(monkeypatch, lambda conn: conn.execute(
        update(User.__table__).where(User.__table__.c.id == portal.ids['admin'])
        .values(is_admin=False)))
    status, body = _post(portal.client('admin'), url,
                         **_lifecycle_form(portal, 'admin'))
    assert status == 403 and body['success'] is False, body
    assert portal.record(vmid) == before
    assert vmid in portal.fake.guests and portal.deletes() == []


# Catches a member moved to another group while the request waited still
# changing the old group's lab.
@pytest.mark.parametrize('url', ['/extend', '/destroy'])
def test_member_moved_while_waiting_for_lock_is_refused(portal, monkeypatch, url):
    vmid = portal.ordinary_record()
    before = portal.record(vmid)
    _lifecycle_lock_after(monkeypatch, lambda conn: conn.execute(
        update(StudentGroupMember.__table__)
        .where(StudentGroupMember.__table__.c.user_id == portal.ids['member'])
        .values(group_id=portal.ids['team-b'])))
    status, body = _post(portal.client('member'), url,
                         **_lifecycle_form(portal, 'member', 'Ordinary Lab'))
    assert (status, body) == (403, {'success': False, 'error': (
        f'You can only {url[1:]} your own deployment groups')})
    assert portal.record(vmid) == before
    assert vmid in portal.fake.guests and portal.deletes() == []
