"""The people, groups, labs and the game of the preview.

Every lab that staff see in tests/fixtures/lab_api/labs.json is in the database,
with the same numbers, and its machines are on pretend servers that answer as
the example says. So the portal itself answers what the example says.
"""

import json
import time
from datetime import datetime, timedelta

from app.backend_health import DOWN, UP
from app.backends import register_backend_factory
from app.backends.base import BackendError, LaunchedVM
from app.backends.template_spec import displayed_spec
from app.deploy_order_log import FULL, NO_ROOM, PLACED
from app.models import (
    BackendHealth, DeployOrderEvent, KothFlag, KothGame, KothTeam, LaunchClaim,
    StudentGroup, StudentGroupMember, User, VMRecord, db)
from app.proxmox_service import guest_description
from app.routes.koth_admin import _materialize_koth_boxes
from app.routes.vm_creation import (
    FAILED_DEPLOY_MARKER, build_group_vm_name, build_koth_vm_name, build_vm_name)
from app.template_manager import (
    get_deployment_group_by_name, get_template_for_vm, load_template_config)
from tests.backends.fake_backend import FakeBackend
from tests.lab_api import cases
from tests.preview.proxmox import ADDRESS_AFTER, address_for

# Name and members of each group by short name
GROUPS = {
    'team-1': ('Team One', ('student', 'student02', 'player')),
    'team-2': ('Team Two', ('student03',)),
    'team-3': ('Team Three', ('student04',)),
}
# What two of them are called where names as bad as they get are wanted
BAD_NAMES = {
    'team-2': 'Team-With-A-Name-That-Has-No-Space-And-Goes-On-And-On-0123456789',
    'team-3': "<b>Team</b> & 'Three'",
}
# They own labs and are the rivals in the game; nobody signs in as one of them.
OTHERS = {'student02': 'Mia Berg', 'student03': 'Jonas Keller', 'student04': 'Lena Brandt'}
# Name, value, points and host of the flags in the game
FLAGS = (
    ('first steps', 'flag{you-are-in}', 10, None),
    ('page for administrators', 'flag{web-admin-page}', 15, 'web'),
    ('mail of the boss', 'flag{read-the-inbox}', 20, 'mail'),
    ('shared folder', 'flag{open-to-everyone}', 20, 'files'),
    ('table of passwords', 'flag{never-in-plain-text}', 30, 'database'),
    ('inside the vault', 'flag{the-last-door}', 50, 'vault'),
)
GAME_COLORS = {'team-1': 'red', 'team-2': 'blue', 'team-3': 'green'}
# The labs of catalog.yaml that do not start: this machine fails, and here nobody
# gets an answer.
FAULTY, SILENT = ('Faulty Server', 'db01'), 'Silent Server'


class PreviewBackend(FakeBackend):
    """A pretend cloud whose machines are as the example says."""

    def __init__(self, name):
        super().__init__(name)
        self.router_configured = name == 'gcp'
        self.examples = {}
        self.pace = 0  # As in proxmox.py
        self._created = {}  # number of a machine that was created here -> (slot, when)

    def add(self, record, host):
        self.examples[record.vmid] = host
        self.instances[record.vmid] = LaunchedVM(
            vmid=record.vmid, vm_type=record.vm_type, location=record.node,
            network_slot=record.network_slot, provider_id=record.provider_id)
        self._instance_tags[record.vmid] = {
            'vm_name': record.vm_name, 'deployment_id': record.deployment_id}
        self.expiry[record.vmid] = int(record.expires_at.timestamp())

    def _work(self, seconds):
        if self.pace:
            time.sleep(seconds * self.pace)

    def ensure_slot(self, slot):
        self._work(2)
        super().ensure_slot(slot)

    def create(self, spec, location, **options):
        self._work(5)
        launched = super().create(spec, location, **options)
        self._created[spec.vmid] = spec.network_slot, time.monotonic()
        return launched

    def destroy(self, ref, policy):
        self._work(3)
        super().destroy(ref, policy)

    def status(self, ref):
        state = self.examples.get(ref.vmid, {}).get('state')
        if state == 'unknown':
            raise BackendError('this server does not answer')
        return 'stopped' if state == 'off' else super().status(ref)

    def ip_addresses(self, ref):
        if ref.vmid in self._created:
            slot, began = self._created[ref.vmid]
            is_ready = time.monotonic() - began >= ADDRESS_AFTER * self.pace
            return [address_for(slot, ref.vmid)] if is_ready else []
        if ref.vmid not in self.examples:
            return super().ip_addresses(ref)
        address = self.examples[ref.vmid]['address']
        return [address] if address else []


def register(app):
    proxmox = app.extensions['preview_proxmox']
    clouds = {name: PreviewBackend(name) for name in ('aws', 'gcp')}
    app.extensions['preview_clouds'] = tuple(clouds.values())
    for name, backend in clouds.items():
        register_backend_factory(name, lambda backend=backend: backend)

    # The tests of the portal that load this file want the bad names too.
    bad_names = app.extensions.get('preview_bad_names', True)
    people, groups = _add_people(bad_names)
    game = KothGame(name='Friday Game', deployment_group_name='Arena', entry_vlan_tag=1901,
                    internal_vlan_tag=2901, status='active', is_active=True, claim_mode='both',
                    started_at=datetime.now(), duration_minutes=120,
                    ends_at=datetime.now() + timedelta(minutes=120), created_by=people['staff'].id)
    db.session.add(game)
    db.session.flush()

    catalog = load_template_config()
    for example in cases('labs').values():
        if example['scope'] == 'all':
            _add_lab(example['lab'], catalog, people, groups, game, proxmox, clouds)
    for group in catalog['deployment_groups']:
        for machine in group['templates']:
            for node, vmid in machine.get('template_locations', {}).items():
                proxmox.add_guest(vmid, f"template-{machine['name']}", node=node, template=1)
                if group['display_name'] == SILENT:
                    proxmox.silent_templates.add(vmid)
                elif (group['display_name'], machine['name']) == FAULTY:
                    proxmox.faulty_templates.add(vmid)
    db.session.flush()
    _add_game(game, groups, proxmox)
    _add_deploy_order()
    _add_unsettled(groups, proxmox, bad_names)
    db.session.commit()


def _add_people(bad_names=True):
    people = {user.login_id: user for user in User.query}
    for days, (login, full_name) in enumerate(OTHERS.items(), 2):
        people[login] = User(login_id=login, full_name=full_name, session_version=1,
                             password_hash='none', last_login=datetime.now() - timedelta(days=days))
        db.session.add(people[login])
    for number, user in enumerate(people.values()):
        user.entry_vlan_tag, user.internal_vlan_tag = 1101 + number, 2101 + number
    groups = {}
    for number, (name, (display_name, _members)) in enumerate(GROUPS.items()):
        groups[name] = StudentGroup(name=name,
                                    display_name=BAD_NAMES.get(name, display_name) if bad_names else display_name,
                                    entry_vlan_tag=1501 + number, internal_vlan_tag=2501 + number)
        db.session.add(groups[name])
    db.session.flush()
    for name, (_display_name, members) in GROUPS.items():
        for login in members:
            # Only the preview has all of these accounts.
            if login in people:
                db.session.add(StudentGroupMember(group_id=groups[name].id, user_id=people[login].id))
    return people, groups


def _add_lab(lab, catalog, people, groups, game, proxmox, clouds):
    """The records of one example, and its machines on the pretend servers."""
    owner = lab['staff']['owner']
    group = groups.get(owner)
    in_game = lab['until_game_ends']
    # Staff launch the labs of groups here, and the game.
    creator = people['student' if group and not lab['managed_by_staff'] else
                     'staff' if group or in_game else owner]
    backend = lab['runs_on']['kind']
    is_leftover = lab['state'] == 'being_removed'
    for host in lab['hosts']:
        numbers = host['staff']
        template_name = f"{lab['name']}/{host['name']}"
        if in_game:
            vm_name = build_koth_vm_name(game.id, host['name'])
        elif group:
            vm_name = build_group_vm_name(owner, host['name'])
        else:
            vm_name = build_vm_name(owner, host['name'])
        size = displayed_spec(
            get_template_for_vm(catalog, template_name) or {'type': 'qemu'}, backend)
        record = VMRecord(
            id=numbers['record_id'], vmid=numbers['vmid'], node=numbers['node'],
            deploy_tier=numbers['tier'], backend=backend, vm_name=vm_name, vm_type=size['type'],
            provider_id=None if backend == 'proxmox' else f"provider-{numbers['vmid']}",
            # A machine from before launches were recorded has none.
            deployment_id=None if lab['launch'].startswith('record-') else lab['launch'],
            network_slot=None if backend == 'proxmox' else (
                creator.entry_vlan_tag if host['entry'] else creator.internal_vlan_tag),
            template_name=f'{FAILED_DEPLOY_MARKER}/{template_name}' if is_leftover else template_name,
            student_name=str(game.id) if in_game else owner, created_by_user_id=creator.id,
            owner_group_id=group.id if group else None, koth_game_id=game.id if in_game else None,
            staff_managed=lab['managed_by_staff'], is_entry_point=host['entry'],
            networks=','.join(host['networks']) if host['networks'] else None,
            memory=size['memory'], cores=size['cores'], storage=size['storage'],
            replaced_at=(datetime.now() if any(notice['kind'] == 'replaced' for notice in lab['notices'])
                         else None),
            expires_at=game.ends_at if in_game else (
                datetime.now() + timedelta(seconds=lab['seconds_left'])))
        db.session.add(record)
        if backend == 'proxmox':
            proxmox.add_guest(
                record.vmid, vm_name, node=record.node, vm_type=record.vm_type,
                status='stopped' if host['state'] == 'off' else 'running',
                description=guest_description(record.expires_at, record.deployment_id),
                ips=[host['address']] if host['address'] else [])
        else:
            clouds[backend].add(record, host)


def _add_game(game, groups, proxmox):
    """A game that has just been deployed: nobody holds a host, and nobody has a
    point."""
    for name, color in GAME_COLORS.items():
        db.session.add(KothTeam(
            game_id=game.id, student_group_id=groups[name].id, color=color,
            display_name=groups[name].display_name, submission_token=KothTeam.new_token()))
    records = VMRecord.query.filter_by(koth_game_id=game.id).order_by(VMRecord.id).all()
    for record in records:
        ips = proxmox.guests[record.vmid]['ips']
        if record.networks == 'entry,internal':
            ips.append(address_for(game.internal_vlan_tag, record.vmid))
    group = get_deployment_group_by_name(load_template_config(), game.deployment_group_name)
    boxes = {box.name: box for box in _materialize_koth_boxes(game, group, records, reuse_existing=False)}
    for box, record in zip(boxes.values(), records):
        # Nobody has asked for the last one; the first check finds it, and so does
        # "refresh addresses".
        box.ips = proxmox.guests[record.vmid]['ips'] if record is not records[-1] else []
    for name, value, points, host in FLAGS:
        db.session.add(KothFlag(game_id=game.id, box_id=boxes[host].id if host else None,
                                name=name, value=value, points=points))


def _add_deploy_order():
    """What the settings page tells about the order of the places."""
    now = datetime.now()
    for backend, state, reachable, reason, minutes in (
            ('proxmox', UP, True, 'it answers', 300),
            ('aws', DOWN, False, 'no answer within 5 seconds', 22),
            ('gcp', UP, True, 'it answers', 300)):
        db.session.add(BackendHealth(
            backend=backend, state=state, reachable=reachable, reason=reason,
            since=now - timedelta(minutes=minutes), checked_at=now.timestamp(), probing_until=0))
    full = json.dumps([{'tier': 1, 'backend': 'proxmox', 'state': FULL,
                        'reason': '84 of 80 percent of the memory'}])
    for hours, owner, outcome, backend, tier in (
            (30, 'student02', PLACED, 'aws', 2), (5, 'student03', PLACED, 'aws', 2),
            (1, 'student04', NO_ROOM, None, None)):
        db.session.add(DeployOrderEvent(
            created_at=now - timedelta(hours=hours), deployment_group_name='Linux Basics',
            owner=owner, outcome=outcome, backend=backend, tier=tier, skipped=full))


def _add_unsettled(groups, proxmox, bad_names):
    """The launches that the examples call unsettled. The portal settles the first
    one by itself; for the others, staff have to look."""
    for name in ('after_restart', 'not_provable', *(['hostile_name'] if bad_names else [])):
        launch = cases('unsettled')[name]['unsettled']
        for machine in launch['machines']:
            if name != 'after_restart':
                proxmox.add_guest(machine['vmid'], 'of-somebody-else', node=machine['node'])
            db.session.add(LaunchClaim(
                vmid=machine['vmid'], backend='proxmox', deployment_id=launch['deployment'],
                request_id=f"{launch['deployment']}-{machine['vmid']}", student_name=launch['owner'],
                owner_group_id=groups[launch['owner']].id if launch['owner'] in groups else None,
                template_name=f"{FAILED_DEPLOY_MARKER}/{launch['lab']}/machine",
                entry=json.dumps({
                    **machine, 'backend': 'proxmox', 'deployment_id': launch['deployment'],
                    'vm_name': 'machine', 'vm_type': 'qemu', 'student_name': launch['owner'],
                    'template_name': f"{FAILED_DEPLOY_MARKER}/{launch['lab']}/machine"}),
                sent_at=(datetime.now() - timedelta(minutes=12)).timestamp()))
