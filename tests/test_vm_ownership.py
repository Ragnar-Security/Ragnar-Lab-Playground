"""Who may change or destroy a guest when requests overlap.

Owner and machine names may both hold hyphens, so two owners can build the
same VM name, and a clone has no record until its deploy commits. These tests
overlap requests at a chosen point, with events or with a second request made
from inside the first, never with sleeps.

Every route runs through production code; only the Proxmox API is a fake.
"""

import hashlib
import io
import json
import os
import threading
from contextlib import contextmanager
from datetime import timedelta

import pytest
import yaml
from sqlalchemy import event

from app import launch_claims
from app.models import (
    KothGame, KothTeam, StudentGroup, StudentGroupMember, User, VMRecord, db,
)
from app.proxmox_service import get_next_available_vmid
from app.routes import vm_lifecycle
from app.routes.vm_lifecycle import LAUNCH_GONE, LAUNCH_MISSING
from app.untracked_survivors import recover_untracked_survivors
from tests.backends.proxmox_case import forget_proxmox_caches
from tests.launches import key_of_lab
from tests.test_admin_only_groups import (
    KNOWN_LAUNCH, MADE_HERE, _listed_labs, _post, _preflight, _write_survivor, catalog, machine, ordinary_lab,
    portal, solo_lab,  # noqa: F401 - portal is a fixture
)


@contextmanager
def _deploy_held(portal, hook, login, lab):
    """Run `login`'s /create in a thread, held at the fake's `hook`
    (before_clone or on_start) until the block ends; yields the response
    holder, filled once the block has ended."""
    reached, release = threading.Event(), threading.Event()
    result = {}

    def hold(_vmid):
        if not reached.is_set():
            reached.set()
            assert release.wait(10)

    def deploy():
        result['answer'] = _post(portal.client(login), '/create', deployment_group=lab)

    setattr(portal.fake, hook, hold)
    worker = threading.Thread(target=deploy)
    worker.start()
    try:
        assert reached.wait(10)
        yield result
    finally:
        release.set()
        worker.join(10)


# --- one VM name, two owners ---------------------------------------------------

# Catches a deploy destroying another owner's clone that carries the same name
# and has no record yet, or cloning a second guest of that name beside it.
@pytest.mark.parametrize('stage', ['before_clone', 'on_start'])
def test_a_deploy_never_takes_another_owners_unrecorded_name(portal, stage):
    portal.set_catalog(catalog(
        solo_lab('Web Lab', [machine('web-box', entry_point=True)]),
        solo_lab('Box Lab', [machine('box', entry_point=True)])))
    with portal.app.app_context():
        neighbour = User(login_id='loner-web', entry_vlan_tag=105,
                         internal_vlan_tag=205, session_version=1)
        neighbour.set_password('Correct-Horse-9')
        db.session.add(neighbour)
        db.session.commit()
        portal.ids['loner-web'] = neighbour.id

    with _deploy_held(portal, stage, 'loner', 'Web Lab') as first:
        status, body = _post(portal.client('loner-web'), '/create',
                             deployment_group='Box Lab')
        assert status == 409 and body['success'] is False, body
        assert portal.deletes() == [] and len(portal.clones()) == 1
    assert first['answer'][1]['success'] is True, first
    assert [guest['name'] for guest in portal.fake.guests.values()].count(
        'student-loner-web-box') == 1

    # The name is free again once the first lab is gone.
    status, body = _post(portal.client('loner'), '/destroy',
                         launch=key_of_lab(portal.app, 'Web Lab'))
    assert body['success'] is True, body
    status, body = _post(portal.client('loner-web'), '/create', deployment_group='Box Lab')
    assert body['success'] is True, body


# --- a nested proxmox name -----------------------------------------------------

RENAMED = dict(machine('entry', entry_point=True), proxmox={'name': 'web'})


# Catches the pre-flight looking for a machine under a name its clone never
# gets: its straggler survives, and an unrelated guest blocks the lab.
def test_preflight_uses_the_name_the_clone_gets(portal):
    portal.set_catalog(catalog(ordinary_lab(machines=[RENAMED])))
    portal.survivor(820, 'group-team-a-web')
    status, body = _post(portal.client('member'), '/create',
                         deployment_group='Ordinary Lab')
    assert body['success'] is True, body
    assert 820 not in portal.fake.guests
    with portal.app.app_context():
        assert [record.vm_name for record in VMRecord.query.filter_by(destroyed=False)] == [
            'group-team-a-web']


def test_preflight_ignores_a_guest_under_the_overridden_name(portal):
    portal.add_record(vmid=821, vm_name='group-team-a-entry',
                      template_name='Other Lab/entry', created_by='member',
                      student_name='team-a', owner_group='team-a')
    assert _preflight(portal, [RENAMED], lab='Ordinary Lab') == ('fresh', [])


# --- a group changing while its machines are created ---------------------------

def _apply_groups(client, group):
    raw = yaml.safe_dump({'groups': [group]}).encode()
    return client.post('/admin/groups/yaml/apply', data={
        'file': (io.BytesIO(raw), 'groups.yaml'),
        'plan_token': hashlib.sha256(raw).hexdigest(),
    }, content_type='multipart/form-data')


# Catches a group renumbered or deleted under a clone that already carries its
# VLANs and has no record to show for it.
@pytest.mark.parametrize('change', ['put', 'import', 'delete'])
def test_a_deploying_group_keeps_its_vlans_and_its_row(portal, change):
    admin = portal.client('admin')
    url = f"/admin/groups/{portal.ids['team-a']}"
    with _deploy_held(portal, 'before_clone', 'member', 'Ordinary Lab') as deploy:
        if change == 'put':
            response = admin.put(url, json={'entry_vlan_tag': 355,
                                            'internal_vlan_tag': 455})
        elif change == 'import':
            response = _apply_groups(admin, {
                'name': 'team-a', 'display_name': 'Team A', 'members': ['member'],
                'entry_vlan_tag': 355, 'internal_vlan_tag': 455})
        else:
            response = admin.delete(url + '?confirm_destroy=1')
        assert response.status_code == 409, response.data
        # Only the VLAN pair is in use; the rest of the group stays editable.
        assert admin.put(url, json={'display_name': 'Renamed'}).status_code == 200
    assert deploy['answer'][1]['success'] is True, deploy
    with portal.app.app_context():
        group = db.session.get(StudentGroup, portal.ids['team-a'])
        assert (group.entry_vlan_tag, group.internal_vlan_tag) == (300, 400)
        vmid = VMRecord.query.filter_by(owner_group_id=group.id).one().vmid
    assert 'tag=300' in portal.fake.guests[vmid]['config']['net0']

    # Free again once the lab is gone.
    assert admin.delete(url + '?confirm_destroy=1').status_code == 200
    assert vmid not in portal.fake.guests


# --- deleting a group ----------------------------------------------------------

@pytest.fixture
def neighbours(portal):
    """team-a and team-a-b, whose labs can both make group-team-a-b-entry."""
    portal.set_catalog(catalog(
        ordinary_lab('Lab One', [machine('b-entry', entry_point=True)]),
        ordinary_lab('Lab Two', [machine('entry', entry_point=True)])))
    with portal.app.app_context():
        group = StudentGroup(name='team-a-b', display_name='Team A B',
                             entry_vlan_tag=302, internal_vlan_tag=402)
        db.session.add(group)
        db.session.commit()
        portal.ids['team-a-b'] = group.id
    return portal


def _delete_group(portal, name='team-a'):
    return portal.client('admin').delete(
        f'/admin/groups/{portal.ids[name]}?confirm_destroy=1')


def _group_exists(portal, name='team-a'):
    with portal.app.app_context():
        return db.session.get(StudentGroup, portal.ids[name]) is not None


# Catches a group's deletion destroying a neighbour's recorded VM by its name.
def test_deleting_a_group_leaves_a_neighbours_recorded_vm(neighbours):
    vmid = neighbours.add_record(
        vmid=850, vm_name='group-team-a-b-entry', template_name='Lab Two/entry',
        created_by='admin', student_name='team-a-b', owner_group='team-a-b')
    before = neighbours.record(vmid)
    response = _delete_group(neighbours)
    assert response.status_code == 200, response.data
    assert not _group_exists(neighbours)
    assert vmid in neighbours.fake.guests
    assert neighbours.record(vmid) == before


# Catches an untracked guest that either group could have made being destroyed
# with one of them.
def test_deleting_a_group_refuses_a_guest_of_unclear_owner(neighbours):
    own = neighbours.add_record(
        vmid=851, vm_name='group-team-a-entry', template_name='Lab Two/entry',
        created_by='member', student_name='team-a', owner_group='team-a')
    neighbours.fake.add_guest(850, 'group-team-a-b-entry', node='node1')
    response = _delete_group(neighbours)
    assert response.status_code == 409, response.data
    assert _group_exists(neighbours)
    assert {850, own} <= set(neighbours.fake.guests)
    assert neighbours.deletes() == []


# Catches the current catalog being taken as proof that no other group could
# have made a guest: a lab since dropped from it may have.
@pytest.mark.parametrize('labs', [
    [ordinary_lab('Lab One', [machine('b-entry', entry_point=True)])],
    [ordinary_lab('Lab Three', [machine('other', entry_point=True)])],
], ids=['only-this-groups-lab', 'neither-lab'])
def test_a_retired_lab_still_makes_the_owner_unclear(neighbours, labs):
    neighbours.set_catalog(catalog(*labs))
    neighbours.fake.add_guest(850, 'group-team-a-b-entry', node='node1')
    response = _delete_group(neighbours)
    assert response.status_code == 409, response.data
    error = response.get_json()['error']
    assert 'group-team-a-b-entry (VMID 850 on node1)' in error
    assert _group_exists(neighbours)
    assert 850 in neighbours.fake.guests and neighbours.deletes() == []


def _survivors(*entries):
    with open(os.environ['UNTRACKED_SURVIVORS_FILE'], 'w', encoding='utf-8') as handle:
        for vmid, owner in entries:
            handle.write(json.dumps({
                'vmid': vmid, 'node': 'node1', 'vm_name': 'group-team-a-b-entry',
                'vm_type': 'qemu', 'backend': 'proxmox', 'student_name': 'someone',
                'template_name': 'failed-deploy-leftover/Lab/entry',
                'owner_group_id': owner}) + '\n')


# Catches a guest whose claims disagree, or that is claimed only through its
# name, being skipped (its VLANs are then given away under it) or destroyed.
@pytest.mark.parametrize('claims', [
    [(840, 'team-a'), (999, 'team-a-b')],
    [(840, 'team-a-b'), (999, 'team-a')],
    [(840, 'team-a'), (840, 'team-a-b')],
    [(999, 'team-a-b')],
    [(999, 'team-a')],
    [(840, None)],
], ids=['vmid-ours', 'vmid-theirs', 'same-vmid', 'name-theirs', 'name-ours',
        'no-owner'])
def test_conflicting_survivor_claims_refuse_the_deletion(neighbours, claims):
    neighbours.fake.add_guest(840, 'group-team-a-b-entry', node='node1')
    _survivors(*((vmid, neighbours.ids.get(owner)) for vmid, owner in claims))
    response = _delete_group(neighbours)
    assert response.status_code == 409, response.data
    assert _group_exists(neighbours)
    assert 840 in neighbours.fake.guests and neighbours.deletes() == []


# Catches an agreed claim of the neighbour's blocking this group for good.
def test_a_survivor_that_is_the_neighbours_does_not_block_the_deletion(neighbours):
    neighbours.fake.add_guest(840, 'group-team-a-b-entry', node='node1')
    _survivors((840, neighbours.ids['team-a-b']))
    response = _delete_group(neighbours)
    assert response.status_code == 200, response.data
    assert 840 in neighbours.fake.guests


# Catches a survivor imported between the two reads being seen by neither.
def test_a_survivor_imported_during_the_check_is_still_seen(neighbours, monkeypatch):
    from app.routes import student_groups
    neighbours.fake.add_guest(840, 'group-team-a-b-entry', node='node1')
    _survivors((840, neighbours.ids['team-a-b']))
    real = student_groups.pending_survivors
    reads = []

    def import_after_read():
        entries = real()
        reads.append(entries)
        if len(reads) == 2:  # The one that sorts the listed guests.
            os.unlink(os.environ['UNTRACKED_SURVIVORS_FILE'])
            neighbours.add_record(
                vmid=840, vm_name='group-team-a-b-entry', template_name='Lab Two/entry',
                created_by='admin', student_name='team-a-b', owner_group='team-a',
                guest=False)
        return entries
    monkeypatch.setattr(student_groups, 'pending_survivors', import_after_read)
    response = _delete_group(neighbours)
    # The file named the neighbour and the record this group: both were read.
    assert response.status_code == 409, response.data
    assert 840 in neighbours.fake.guests


def test_unreadable_survivor_files_refuse_the_deletion(neighbours):
    os.makedirs(os.environ['UNTRACKED_SURVIVORS_FILE'])
    neighbours.fake.add_guest(851, 'group-team-a-entry', node='node1')
    response = _delete_group(neighbours)
    assert response.status_code == 503, response.data
    assert _group_exists(neighbours) and 851 in neighbours.fake.guests


# Catches a group's networks being given away while a machine that only the
# survivor file knows, on Proxmox or a cloud, may still use them.
@pytest.mark.parametrize('listed,backend', [
    (True, 'proxmox'), (False, 'proxmox'), (False, 'aws')])
def test_a_group_waits_for_its_own_pending_survivor(portal, listed, backend):
    vmid = portal.ordinary_record()
    if listed:
        portal.fake.add_guest(840, 'group-team-a-web', node='node1',
                              description=f"{MADE_HERE}\nDeployment: {'a' * 32} g1")
        portal.fake.guests[840]['config']['vmgenid'] = 'g1'
    _write_survivor(os.environ['UNTRACKED_SURVIVORS_FILE'], vm_name='group-team-a-web',
                    template_name='failed-deploy-leftover/Ordinary Lab/web',
                    owner_group_id=portal.ids['team-a'], backend=backend, deployment_id='a' * 32,
                    vm_type='qemu' if backend == 'proxmox' else backend)
    response = _delete_group(portal)
    assert response.status_code == 409, response.data
    assert 'group-team-a-web (VMID 840)' in response.get_json()['error']
    assert _group_exists(portal)
    assert vmid in portal.fake.guests and portal.deletes() == []

    if backend == 'proxmox':
        # Imported, it is a record like any other.
        with portal.app.app_context():
            recover_untracked_survivors()
        assert _delete_group(portal).status_code == 200
        assert not {vmid, 840} & set(portal.fake.guests)


# Catches a VLAN pair being given away while a machine that only the survivor
# file knows may still use it.
@pytest.mark.parametrize('change', ['put', 'import'])
def test_a_group_with_a_pending_survivor_keeps_its_vlans(portal, change):
    _write_survivor(os.environ['UNTRACKED_SURVIVORS_FILE'], vm_name='group-team-a-web',
                    template_name='failed-deploy-leftover/Ordinary Lab/web',
                    owner_group_id=portal.ids['team-a'])
    admin = portal.client('admin')
    url = f"/admin/groups/{portal.ids['team-a']}"
    if change == 'put':
        response = admin.put(url, json={'entry_vlan_tag': 355, 'internal_vlan_tag': 455})
    else:
        response = _apply_groups(admin, {
            'name': 'team-a', 'display_name': 'Team A', 'members': ['member'],
            'entry_vlan_tag': 355, 'internal_vlan_tag': 455})
    assert response.status_code == 409, response.data
    assert 'group-team-a-web (VMID 840)' in response.get_json()['error']
    with portal.app.app_context():
        group = db.session.get(StudentGroup, portal.ids['team-a'])
        assert (group.entry_vlan_tag, group.internal_vlan_tag) == (300, 400)
    # The rest of the group stays editable.
    assert admin.put(url, json={'display_name': 'Renamed'}).status_code == 200


# Catches a guest being destroyed with a group because of its name: one that
# another portal on the cluster, or an earlier group of that name, launched.
@pytest.mark.parametrize('notes', [
    '', MADE_HERE, f"{MADE_HERE}\nDeployment: {'e' * 32}"],
    ids=['none', 'no launch', 'unknown launch'])
def test_deleting_a_group_leaves_a_guest_whose_launch_nobody_knows(portal, notes):
    portal.fake.add_guest(840, 'group-team-a-entry', node='node1', description=notes)
    response = _delete_group(portal)
    assert response.status_code == 409, response.data
    assert 'group-team-a-entry (VMID 840 on node1)' in response.get_json()['error']
    assert 840 in portal.fake.guests and _group_exists(portal)


def test_deleting_a_group_takes_the_cleanup_record_of_a_failed_launch(portal):
    portal.leftover(840, 'group-team-a-old', lab='Dropped Lab')
    assert _delete_group(portal).status_code == 200
    assert 840 not in portal.fake.guests and not _group_exists(portal)


# Catches a group's networks being given away while a launch of it may still
# bring a machine up on them.
@pytest.mark.parametrize('backend', ['proxmox', 'aws'])
def test_a_group_keeps_its_networks_while_a_launch_is_open(portal, backend):
    with portal.app.app_context():
        launch_claims.record({
            'vmid': 840, 'node': 'node1', 'backend': backend, 'deployment_id': 'd' * 32,
            'student_name': 'team-a', 'owner_group_id': portal.ids['team-a'],
            'template_name': 'failed-deploy-leftover/Ordinary Lab/entry',
            'vm_name': 'group-team-a-entry', 'vm_type': 'qemu'}, 'request')
    vmid = portal.ordinary_record()
    admin = portal.client('admin')
    url = f"/admin/groups/{portal.ids['team-a']}"
    pair = {'entry_vlan_tag': 355, 'internal_vlan_tag': 455}
    for response in (
            admin.put(url, json=pair),
            _apply_groups(admin, {'name': 'team-a', 'display_name': 'Team A',
                                  'members': ['member'], **pair}),
            _delete_group(portal)):
        assert response.status_code == 409, response.data
        error = response.get_json()['error']
        assert 'group-team-a-entry (VMID 840 on node1)' in error
        assert 'A launch nobody confirmed' in error
    assert vmid in portal.fake.guests and portal.deletes() == []
    with portal.app.app_context():
        assert db.session.get(StudentGroup, portal.ids['team-a']).entry_vlan_tag == 300
        launch_claims.release(840, 'd' * 32)
    assert _delete_group(portal).status_code == 200


# Catches the group row being deleted on the check made before the teardown.
@pytest.mark.parametrize('imported', [False, True])
def test_a_survivor_added_during_the_teardown_keeps_the_group(
        portal, monkeypatch, imported):
    vmid = portal.ordinary_record()

    def add_survivor():
        _write_survivor(os.environ['UNTRACKED_SURVIVORS_FILE'],
                        vm_name='group-team-a-web',
                        template_name='failed-deploy-leftover/Ordinary Lab/web',
                        owner_group_id=portal.ids['team-a'])
        if imported:
            _in_thread(recover_in_context)

    def recover_in_context():
        with portal.app.app_context():
            return recover_untracked_survivors()
    _on_delete_of(portal, monkeypatch, vmid, add_survivor)
    response = _delete_group(portal)
    assert response.status_code == 409, response.data
    assert _group_exists(portal) and portal.record(vmid)['destroyed'] is True


# Catches a guest a create still reserves being swept with the group.
def test_deleting_a_group_refuses_a_reserved_guest(portal):
    with portal.app.app_context():
        vmid = get_next_available_vmid(portal.fake, reservation_id='c' * 32)
    portal.fake.add_guest(vmid, 'group-team-a-entry', node='node1')
    response = _delete_group(portal)
    assert response.status_code == 409, response.data
    assert vmid in portal.fake.guests and _group_exists(portal)


# Catches the VMs being destroyed before the database refuses the group.
def test_deleting_a_koth_team_group_is_refused_before_any_teardown(portal):
    vmid = portal.ordinary_record()
    with portal.app.app_context():
        game = KothGame(name='Arena', deployment_group_name='Arena', status='ended',
                        entry_vlan_tag=550, internal_vlan_tag=551)
        db.session.add(game)
        db.session.flush()
        db.session.add(KothTeam(
            game_id=game.id, student_group_id=portal.ids['team-a'], color='#ff0000',
            submission_token=KothTeam.new_token(), display_name='Team A'))
        db.session.commit()
    response = _delete_group(portal)
    assert response.status_code == 409, response.data
    assert vmid in portal.fake.guests and portal.deletes() == []
    assert portal.record(vmid)['destroyed'] is False and _group_exists(portal)


def _create_game(portal):
    return portal.client('admin').post('/koth/api/games', json={
        'name': 'g', 'deployment_group_name': 'Arena', 'entry_vlan_tag': 550,
        'internal_vlan_tag': 551, 'team_group_ids': [portal.ids['team-a']]})


def _in_thread(call):
    """`call`'s answer, from a thread and so a database session of its own."""
    answers = []
    other = threading.Thread(target=lambda: answers.append(call()))
    other.start()
    other.join(10)
    assert not other.is_alive()
    return answers[0]


# Catches a game taking a group as a team while the group's VMs are being
# destroyed, which then makes the database refuse to delete the group.
def test_a_group_being_deleted_cannot_join_a_koth_game(portal, monkeypatch):
    vmid = portal.ordinary_record()
    games = []
    _on_delete_of(portal, monkeypatch, vmid,
                  lambda: games.append(_in_thread(lambda: _create_game(portal))))
    response = _delete_group(portal)
    assert response.status_code == 200, response.data
    assert [game.status_code for game in games] == [409]
    assert not _group_exists(portal)
    with portal.app.app_context():
        assert (KothGame.query.count(), KothTeam.query.count()) == (0, 0)


# Catches a deletion starting while a game that takes the group is not yet
# committed, and so not visible to the deletion's check.
def test_a_group_joining_a_koth_game_cannot_be_deleted(portal, monkeypatch):
    vmid = portal.ordinary_record()
    deletions = []
    real = KothTeam.new_token

    def delete_meanwhile():
        deletions.append(_in_thread(lambda: _delete_group(portal)))
        return real()
    monkeypatch.setattr(KothTeam, 'new_token', delete_meanwhile)
    assert _create_game(portal).status_code == 201
    assert [deletion.status_code for deletion in deletions] == [409]
    assert vmid in portal.fake.guests and _group_exists(portal)


# Catches a running lab deploy stopping a game from being created.
def test_a_deploying_group_can_join_a_koth_game(portal):
    with _deploy_held(portal, 'before_clone', 'member', 'Ordinary Lab') as deploy:
        assert _create_game(portal).status_code == 201
    assert deploy['answer'][1]['success'] is True, deploy


# Catches the group row being deleted on the check made before the teardown.
def test_a_team_added_during_the_teardown_keeps_the_group(portal, monkeypatch):
    vmid = portal.ordinary_record()

    def add_team():
        with db.engine.begin() as conn:
            game_id = conn.execute(KothGame.__table__.insert().values(
                name='Arena', deployment_group_name='Arena',
                entry_vlan_tag=550, internal_vlan_tag=551)).inserted_primary_key[0]
            conn.execute(KothTeam.__table__.insert().values(
                game_id=game_id, student_group_id=portal.ids['team-a'],
                color='#ff0000', submission_token='t' * 32, display_name='Team A'))
    _on_delete_of(portal, monkeypatch, vmid, add_team)
    response = _delete_group(portal)
    assert response.status_code == 409, response.data
    assert 'already destroyed' in response.get_json()['error']
    assert _group_exists(portal) and portal.record(vmid)['destroyed'] is True


# Catches the retained destroyed records blocking the group's own deletion on
# a database that enforces foreign keys: one built from the models, and one an
# earlier release built without an ON DELETE action.
@pytest.mark.parametrize('ondelete', ['SET NULL', None])
def test_deleting_a_group_with_enforced_foreign_keys(portal, monkeypatch, ondelete):
    def enforce(connection, _record):
        connection.execute('PRAGMA foreign_keys=ON')

    with portal.app.app_context():
        [owner] = [constraint for constraint in VMRecord.__table__.foreign_key_constraints
                   if constraint.referred_table.name == 'student_groups']
        if ondelete is None:
            VMRecord.__table__.drop(db.engine)
            monkeypatch.setattr(owner, 'ondelete', None)
            VMRecord.__table__.create(db.engine)
        assert owner.ondelete == ondelete
        event.listen(db.engine, 'connect', enforce)
        db.engine.dispose()
    vmid = portal.ordinary_record()
    response = _delete_group(portal)
    assert response.status_code == 200, response.data
    assert not _group_exists(portal) and vmid not in portal.fake.guests
    record = portal.record(vmid)
    assert record['destroyed'] is True and record['owner_group_id'] is None


# --- a record retired while its lab is being destroyed --------------------------

def _on_delete_of(portal, monkeypatch, vmid, change):
    """Run `change` once, when Proxmox is asked to delete `vmid`."""
    answer = portal.fake.handle
    pending = [change]

    def handle(method, parts, kwargs):
        if method == 'DELETE' and parts[3:] == (str(vmid),) and pending:
            pending.pop()()
        return answer(method, parts, kwargs)
    monkeypatch.setattr(portal.fake, 'handle', handle)


def _three_machine_lab(portal):
    for index in range(3):
        vmid, name = 801 + index, f'group-team-a-m{index}'
        portal.add_record(
            vmid=vmid, vm_name=name, template_name=f'Ordinary Lab/m{index}',
            created_by='member', student_name='team-a', owner_group='team-a',
            deployment_id=KNOWN_LAUNCH, guest=False)
        portal.fake.add_guest(vmid, name, node='node1', status='running',
                              description=f'{MADE_HERE}\nDeployment: {KNOWN_LAUNCH} g1')
        portal.fake.guests[vmid]['config']['vmgenid'] = 'g1'
    return [801, 802, 803]


def _retire(portal, vmid):
    """What another request that destroyed `vmid` leaves: no row, no guest."""
    del portal.fake.guests[vmid]
    with db.engine.begin() as conn:
        conn.execute(VMRecord.__table__.delete().where(VMRecord.__table__.c.vmid == vmid))


# Catches one record retired by another request ending the batch with a group
# left behind its destroyed VMs, or a lab half destroyed.
@pytest.mark.parametrize('request_', ['delete group', 'destroy lab'])
def test_a_record_retired_meanwhile_does_not_abandon_the_rest(
        portal, monkeypatch, request_):
    first, second, third = _three_machine_lab(portal)
    _on_delete_of(portal, monkeypatch, first, lambda: _retire(portal, second))
    if request_ == 'delete group':
        response = _delete_group(portal)
        assert response.status_code == 200, response.data
        assert not _group_exists(portal)
    else:
        _status, body = _post(portal.client('member'), '/destroy',
                              launch=key_of_lab(portal.app, 'Ordinary Lab'))
        assert body['success'] is True, body
    assert not {first, second, third} & set(portal.fake.guests)
    with portal.app.app_context():
        assert VMRecord.query.filter_by(destroyed=False).count() == 0


# --- two extensions of one deployment --------------------------------------------

@pytest.fixture
def expiring_lab(portal):
    portal.set_catalog(catalog(dict(ordinary_lab(), extend_time_minutes=120)))
    vmid = portal.ordinary_record()
    return vmid, portal.record(vmid)['expires_at']


def _extend(portal):
    return _post(portal.client('member'), '/extend',
                 launch=key_of_lab(portal.app, 'Ordinary Lab', 'team-a'))


# Catches a second request that starts while the first is still writing using
# the same window again.
def test_an_extension_during_an_extension_is_refused(portal, monkeypatch, expiring_lab):
    from app import template_manager
    vmid, expires_at = expiring_lab
    real = template_manager.load_template_config
    second, pending = [], [True]

    def load_and_overlap():
        # /extend reads the catalog between its eligibility check and its writes.
        if pending:
            pending.pop()
            second.append(_in_thread(lambda: _extend(portal)))
        return real()
    monkeypatch.setattr(template_manager, 'load_template_config', load_and_overlap)

    _status, body = _extend(portal)
    assert body['success'] is True, body
    status, body = second[0]
    assert status == 409 and body['success'] is False, body
    assert portal.record(vmid)['expires_at'] == expires_at + timedelta(minutes=120)


# Catches eligibility decided on rows read before another extension committed.
def test_an_extension_decides_on_the_expiry_the_last_one_left(
        portal, monkeypatch, expiring_lab):
    vmid, expires_at = expiring_lab
    real = vm_lifecycle._select_launch
    first, pending = [], [True]

    def select_and_overlap(user, launch):
        selected = real(user, launch)
        if pending:
            pending.pop()
            first.append(_in_thread(lambda: _extend(portal)))
        return selected
    monkeypatch.setattr(vm_lifecycle, '_select_launch', select_and_overlap)

    _status, body = _extend(portal)
    assert body['success'] is False, body
    assert first[0][1]['success'] is True, first
    assert portal.record(vmid)['expires_at'] == expires_at + timedelta(minutes=120)


# Catches a member moved between the lock and the decision extending the new
# group's lab under the old group's lock.
def test_an_extension_never_moves_to_another_deployment(
        portal, monkeypatch, expiring_lab):
    vmid, expires_at = expiring_lab
    theirs = portal.add_record(
        vmid=802, vm_name='group-team-b-entry', template_name='Ordinary Lab/entry',
        created_by='outsider', student_name='team-b', owner_group='team-b')
    their_expiry = portal.record(theirs)['expires_at']
    # Someone else in team-a deployed it, so only the membership selects it.
    with portal.app.app_context():
        VMRecord.query.filter_by(vmid=vmid).one().created_by_user_id = portal.ids['admin']
        db.session.commit()
    real = vm_lifecycle._select_launch
    pending = [True]

    def select_then_move(user, launch):
        selected = real(user, launch)
        if pending:
            pending.pop()
            members = StudentGroupMember.__table__
            with db.engine.begin() as conn:
                conn.execute(members.update()
                             .where(members.c.user_id == portal.ids['member'])
                             .values(group_id=portal.ids['team-b']))
        return selected
    monkeypatch.setattr(vm_lifecycle, '_select_launch', select_then_move)

    status, body = _extend(portal)
    assert status == 404 and body['success'] is False, body
    assert portal.record(vmid)['expires_at'] == expires_at
    assert portal.record(theirs)['expires_at'] == their_expiry


# --- a question asked about one launch and answered after the next -----------------------

def _shown_launch(portal, login='member'):
    """What Extend and Destroy send for the lab that the page shows now."""
    scope = 'all' if login == 'admin' else 'mine'
    [lab] = _listed_labs(portal.client(login), scope).values()
    return {'launch': lab['launch']}


# Catches an answer acting on the lab that another member launched under the
# same name while the question was open.
@pytest.mark.parametrize('login', ['member', 'admin'])
@pytest.mark.parametrize('url', ['/destroy', '/extend'])
def test_an_answer_for_an_earlier_launch_changes_nothing(portal, url, login):
    member = portal.client('member')
    assert _post(member, '/create', deployment_group='Ordinary Lab')[1]['success'] is True
    asked = _shown_launch(portal, login)
    assert _post(member, '/destroy', **asked)[1]['success'] is True
    assert _post(member, '/create', deployment_group='Ordinary Lab')[1]['success'] is True
    now = _shown_launch(portal, login)
    with portal.app.app_context():
        vmid = VMRecord.query.filter_by(destroyed=False).one().vmid
    before = portal.record(vmid)

    assert _post(portal.client(login), url, **asked) == (
        404, {'success': False, 'error': LAUNCH_GONE})
    assert portal.record(vmid) == before and vmid in portal.fake.guests

    assert _post(portal.client(login), url, **now)[1]['success'] is True


# Catches a Destroy that leaves out a machine which the list does not show, and
# one of a page from before the key, which names the lab by its name.
def test_a_lab_with_a_missing_machine_is_destroyed_whole_and_an_old_page_is_refused(portal):
    portal.set_catalog(catalog(ordinary_lab(machines=[
        machine('entry', entry_point=True), machine('inner')])))
    member = portal.client('member')
    assert _post(member, '/create', deployment_group='Ordinary Lab')[1]['success'] is True
    with portal.app.app_context():
        first, second = [record.vmid for record in VMRecord.query.order_by(VMRecord.vmid)]
    del portal.fake.guests[second]
    forget_proxmox_caches()
    [lab] = _listed_labs(member).values()
    assert [host['name'] for host in lab['hosts']] == ['entry']

    old_page = {'deployment_group': 'Ordinary Lab', 'deployment_scope': 'group',
                'group_id': str(portal.ids['team-a']), 'vmids': f'{first},{second}'}
    assert _post(member, '/destroy', **old_page) == (
        400, {'success': False, 'error': LAUNCH_MISSING})
    assert first in portal.fake.guests

    assert _post(member, '/destroy', launch=lab['launch'])[1]['success'] is True
    assert first not in portal.fake.guests
    with portal.app.app_context():
        assert VMRecord.query.filter_by(destroyed=False).count() == 0
