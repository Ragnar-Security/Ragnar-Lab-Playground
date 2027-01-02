"""The labs that run, and the launches that are not settled, as the pages show them.

One entry per launch. Each machine is asked about at its own backend, on one
connection per backend, and a backend that stops answering is asked no further:
its machines are "unknown" and their records stay.

A machine that its backend does not list any more is left out, and its record
goes once that has been so for ORPHAN_CONFIRM_SECONDS.
"""

import importlib
import json
import logging
from collections import OrderedDict
from contextlib import ExitStack
from datetime import datetime
from typing import Iterable, List, Mapping, Optional, Sequence

from flask import current_app
from sqlalchemy import and_, or_, select
from sqlalchemy.orm import joinedload

from . import backend_health, deploy_order, lab_order, proxmox_service, tasks
from .backends import enabled_backends
from .backends.base import BACKEND_PROXMOX
from .backends.template_spec import machine_name
from .lab_jobs import Step
from .lab_places import router_region, runs_on, same_everywhere
from .lab_start import connection_of, start_for
from .lab_topology import path_of, record_networks
from .models import LaunchClaim, StudentGroupMember, VMRecord, _iso_local, db
from .template_manager import get_deployment_group_by_name, load_template_config

logger = logging.getLogger(__name__)

# /extend gives more time in the last hour only.
EXTEND_SECONDS = 3600

# The last address of each machine, for when its backend stops answering: the
# machine runs on, and the command may still work. Lost with a restart.
_last_addresses: 'OrderedDict[tuple, List[str]]' = OrderedDict()
_MAX_LAST_ADDRESSES = 2000

REPLACED = ('You have started a replacement for this lab. The portal deletes this one and '
            'everything on it as soon as it can be reached again.')


def launch_key(record) -> str:
    """Names one launch, in every request that changes it. Machines from before
    launches had a number are a lab of their own each."""
    return record.deployment_id or f'record-{record.id}'


def _marker():
    # Lazy: app.routes imports this module.
    from .routes.vm_creation import FAILED_DEPLOY_MARKER
    return f'{FAILED_DEPLOY_MARKER}/'


def lab_and_host(record):
    """(lab, machine) of a record, also of what a failed launch left. Records
    from before the machine was a part of it have no better name for it: the
    one at the provider says whose it is and where."""
    lab, _, host = (record.template_name or '').removeprefix(_marker()).partition('/')
    return lab, host or 'machine'


# ---- Which labs --------------------------------------------------------------

def _records(user, *, everyone) -> List[VMRecord]:
    query = (VMRecord.query.filter(VMRecord.destroyed.is_(False)).order_by(VMRecord.id)
             .options(joinedload(VMRecord.owner_group)))
    if everyone:
        return query.all()
    groups = select(StudentGroupMember.group_id).where(StudentGroupMember.user_id == user.id)
    started = VMRecord.created_by_user_id == user.id
    if not user.is_admin:
        # As visible_vm_query() has it.
        started = and_(started, VMRecord.owner_group_id.is_(None),
                       VMRecord.staff_managed.is_(False))
    return query.filter(or_(started, VMRecord.owner_group_id.in_(groups)),
                        # A game has a page of its own, and what a failed launch
                        # left is the portal's business.
                        VMRecord.koth_game_id.is_(None),
                        ~VMRecord.template_name.startswith(_marker(), autoescape=True)).all()


def labs_for(user, *, everyone: bool) -> List[dict]:
    """The answer to GET /api/labs. `everyone`, for administrators, adds every
    other person's labs and the numbers that staff work with."""
    from .routes.vm_listing import game_managed_vm_ids
    records = _records(user, everyone=everyone)
    until_game_ends = game_managed_vm_ids(records)
    unreachable, down = backend_health.unreachable_backends(), backend_health.backends_down()
    # Everything is read. A provider can take its time to answer, and no
    # connection to the database may wait for it.
    db.session.close()
    seen = _observe(records, unreachable)
    launches = {}
    for record in records:
        if record.id in seen:
            launches.setdefault(launch_key(record), []).append(record)
    catalog = load_template_config() if launches else {}
    return [_lab(key, members, seen, user, catalog, down, everyone=everyone,
                 in_game=any(record.id in until_game_ends for record in members))
            for key, members in launches.items()]


# ---- Asking the backends -----------------------------------------------------

def _observe(records, unreachable) -> dict:
    """{record id: (state, addresses, whether its whole backend is silent)} of
    every machine that is there, or may be."""
    from .routes.admin import _send_config_issue_webhook
    from .routes.utils import VM_CONFIG_ERROR, VM_MISSING, VM_UNKNOWN, note_vm_state
    from .routes.vm_listing import _RenderBackends
    seen, gone = {}, []
    with ExitStack() as sessions:
        ask = _RenderBackends(sessions, unreachable)
        answers = [(record, *ask.observe(record)) for record in records]
        for record, backend, state, status, addresses, diagnostic in answers:
            is_gone = note_vm_state(record.node, record.vmid, state)
            if state == VM_MISSING:
                # One look at the inventory is one witness, and the record is
                # what keeps the portal responsible for the machine.
                if is_gone:
                    gone.append((record.id, record.vmid, record.node, backend))
                continue
            if state == VM_CONFIG_ERROR:
                logger.error('VM %s (%s) has an unreadable configuration: %s. Remove it with: '
                             'qm destroy %s --purge', record.vmid, record.vm_name, diagnostic,
                             record.vmid)
                _send_config_issue_webhook(record, diagnostic or 'configuration file unreadable')
                word = 'broken'
            elif state == VM_UNKNOWN:
                word = 'unknown'
            else:
                word = _power(backend, record, status)
            seen[record.id] = (word, _with_memory(record, word, addresses), backend is None)
    for record_id, vmid, node, backend in gone:
        try:
            # Looks once more, under the lock of this machine.
            tasks.reconcile_missing_vm_record(backend, record_id, vmid, node)
        except Exception:
            db.session.rollback()
            logger.exception('The record of VM %s, which is gone, could not be closed', vmid)
    return seen


def _with_memory(record, word, addresses) -> List[str]:
    # Numbers are used again, so the time is a part of the key.
    key = (record.id, record.vmid, record.created_at)
    if word == 'unknown':
        return addresses or _last_addresses.get(key, [])
    _last_addresses.pop(key, None)
    if word == 'up' and addresses:
        _last_addresses[key] = addresses
        if len(_last_addresses) > _MAX_LAST_ADDRESSES:
            _last_addresses.popitem(last=False)
    return addresses


# What the providers call a machine that is switched off, or is being. Any other
# word but "running" does not say: one that is still being started, for example.
_OFF = ('stopped', 'stopping', 'shutting-down', 'terminated', 'suspended', 'suspending')


def _power(backend, record, status) -> str:
    """'up', 'off', or 'unknown' unless the provider says one of the two. For
    Proxmox `status` only says that the machine exists; the inventory that this
    was read from knows more."""
    if record.backend == BACKEND_PROXMOX:
        try:
            entry = proxmox_service.get_cluster_vm_index(backend.connect()).get(record.vmid)
            status = (entry or {}).get('status')
        except Exception as error:
            logger.warning('Whether VM %s is switched on is not known: %s', record.vmid, error)
            status = None
    return 'up' if status == 'running' else 'off' if status in _OFF else 'unknown'


def _main_address(record, addresses) -> Optional[str]:
    """One address of a machine. One that is on both networks is reached at the
    outer one, which everybody who may use the lab can reach."""
    if record.is_entry_point and len(addresses) > 1:
        config = importlib.import_module('app.config')
        netgen = config.jumpbox_netgen()
        outer = [band for band in netgen.parse_bands(config.VLAN_BANDS or netgen.DEFAULT_BANDS)
                 if band.name in netgen.ENTRY_BANDS]
        for address in addresses:
            numbers = address.split('.')
            if len(numbers) == 4 and all(number.isdigit() for number in numbers) and any(
                    band.first <= int(numbers[1]) + band.offset <= band.last
                    and int(numbers[2]) == band.third for band in outer):
                return address
    return addresses[0] if addresses else None


# ---- One lab -----------------------------------------------------------------

def _template_of(group: Optional[Mapping], name: str, backend: str) -> Optional[Mapping]:
    """The catalog entry of a machine, by the name it has on its backend, or else
    by the one it has in the catalog."""
    templates = (group or {}).get('templates') or []
    return next(
        (template for template in templates if machine_name(template, backend) == name),
        next((template for template in templates if template.get('name') == name), None))


def hides_address(template: Mapping) -> bool:
    """Whether the catalog keeps the address of this machine for staff. Like a
    game does, it is enough that one of the two places says so."""
    nested = template.get(BACKEND_PROXMOX)
    return bool(template.get('mask_ip')
                or (isinstance(nested, Mapping) and nested.get('mask_ip')))


def address_is_hidden(record, catalog) -> bool:
    """Whether only staff may read the whole address of this machine, for every
    answer that holds one: because it was hidden at launch, or is now. Not for
    the machines of a game."""
    if record.address_hidden:
        return True
    lab, host = lab_and_host(record)
    template = _template_of(get_deployment_group_by_name(catalog, lab), host, record.backend)
    return template is not None and hides_address(template)


def _places_of(catalog, group: Optional[Mapping]) -> List[str]:
    """Where a lab with a deploy_order may run; nowhere if that is not known."""
    order = deploy_order.evaluate(catalog, group, enabled_backends())[0] if group else None
    return [tier.backend for tier in order.tiers] if order is not None else []


def _told(records, group: Optional[Mapping], places: Sequence[str]) -> List[dict]:
    """What a student reads about each machine of a lab that can run in several
    places. Never the name it has where it runs: if nobody knows what the catalog
    calls it, it has a number."""
    told = []
    for number, record in enumerate(records, start=1):
        template = _template_of(group, lab_and_host(record)[1], record.backend)
        facts = (same_everywhere(template, places) if template is not None and places
                 else {'name': f'machine {number}', 'networks': None, 'entry': False})
        told.append({**facts, 'name': record.catalog_name or facts['name']})
    return told


def _lab(key, records, seen, user, catalog, down, *, everyone, in_game) -> dict:
    from .routes.utils import mask_ip_address, may_modify_if_visible
    first, backend = records[0], records[0].backend
    name, _host = lab_and_host(first)
    group = get_deployment_group_by_name(catalog, name)
    is_leftover = first.template_name.startswith(_marker())
    is_replaced = any(record.replaced_at is not None for record in records)
    # Students of such a lab are not told where it runs.
    hides_place = not user.is_admin and first.deploy_tier is not None
    told = _told(records, group, _places_of(catalog, group)) if hides_place else []
    hosts = []
    for index, record in enumerate(records):
        host = lab_and_host(record)[1]
        template = _template_of(group, host, record.backend)
        if hides_place:
            facts = told[index]
        else:
            networks = record_networks(record)
            facts = {'name': host, 'networks': list(networks) if networks else None,
                     'entry': bool(record.is_entry_point)}
        # Its login is needed to use it, and so is told in any case.
        block = (lab_order.machine_block(template)
                 if template is not None and record.backend == BACKEND_PROXMOX else template)
        state, addresses, _silent = seen[record.id]
        address = _main_address(record, addresses) if state in ('up', 'unknown') else None
        masked = bool(address and not user.is_admin and address_is_hidden(record, catalog))
        if masked:
            address = mask_ip_address(address)
        hosts.append({
            **facts,
            'state': 'no_address' if state == 'up' and address is None else state,
            'address': address, 'masked': masked, 'through': None,
            'connect': connection_of(block),
            'start': start_for(block, address, masked=masked),
            **({'staff': {'record_id': record.id, 'vmid': record.vmid, 'node': record.node,
                          'tier': record.deploy_tier}} if everyone else {})})
    if backend == BACKEND_PROXMOX and first.owner_group_id is not None and not hides_place:
        # The members of a group reach its inner network only from a machine
        # that is known to be on both.
        bridge = next((host['name'] for host in hosts if len(host['networks'] or ()) > 1), None)
        for host in hosts:
            if host['networks'] == ['internal']:
                host['through'] = bridge

    left = min(int((record.expires_at - datetime.now()).total_seconds()) for record in records)
    may_change = (not in_game and not is_replaced
                  and all(may_modify_if_visible(user, record) for record in records))
    lab = {
        'launch': key, 'name': name,
        'group': first.owner_group.display_name if first.owner_group is not None else None,
        'state': 'being_removed' if is_leftover else _state([host['state'] for host in hosts]),
        'seconds_left': None if in_game else max(0, left), 'until_game_ends': in_game,
        'managed_by_staff': any(record.staff_managed for record in records),
        'can_extend': may_change and not is_leftover and 0 < left < EXTEND_SECONDS,
        'can_destroy': may_change,
        'runs_on': None if hides_place else runs_on(backend),
        'access_note': importlib.import_module('app.config').ACCESS_NOTES.get(backend) or None,
        'notices': _notices(backend, down, is_silent=all(seen[record.id][2] for record in records),
                            is_replaced=is_replaced, hides_place=hides_place),
        'path': path_of(hosts, router=None if hides_place else router_region(backend),
                        vpn_mode=current_app.config['VPN_MODE']),
        'hosts': hosts,
    }
    if everyone:
        lab['staff'] = {'owner': _owner(first)}
    return lab


def _owner(record) -> str:
    return (record.student_name if record.koth_game_id is None
            else f'koth-{record.koth_game_id}')


def _state(states: Iterable[str]) -> str:
    states = list(states)
    runs = [state in ('up', 'no_address') for state in states]
    if all(state == 'unknown' for state in states):
        return 'unknown'
    return 'up' if all(runs) else 'partly' if any(runs) else 'off'


def _notices(backend, down, *, is_silent, is_replaced, hides_place) -> List[dict]:
    place = backend_health.NAMES[backend]
    notices = []
    if is_silent and hides_place:
        text = ('The place this lab runs on does not answer right now, so its state is not '
                'known.')
    elif is_silent:
        text = (f'{place} does not answer right now, so the state of this lab is not known. It '
                'runs on until its time is up.')
    elif backend in down:
        # Its API answers, but the way to its labs is interrupted.
        what = 'The place this lab runs on' if hides_place else place
        text = (f'{what} cannot be reached right now, so you cannot connect to this lab. It runs '
                'on until its time is up.')
    else:
        text = None
    if text is not None:
        notices.append({'kind': 'unreachable', 'text': text})
    if is_replaced:
        notices.append({'kind': 'replaced', 'text': REPLACED})
    return notices


# ---- What a destroy works on -------------------------------------------------

def plan_destroy(records, *, is_bulk: bool):
    """(machines, steps) of a job that destroys `records`, as they are now. The
    list never changes afterwards, so a restart goes on with the same one.
    `is_bulk`: chosen by staff from several labs, so each names its own."""
    catalog = load_template_config()
    machines = []
    for record in records:
        lab, host = lab_and_host(record)
        networks = record_networks(record)
        machine = {'name': host, 'record_id': record.id, 'vmid': record.vmid,
                   'networks': list(networks) if networks else None,
                   'entry': bool(record.is_entry_point)}
        if is_bulk:
            machine.update(lab=lab, owner=_owner(record))
        machines.append(machine)
    if not is_bulk and records[0].deploy_tier is not None:
        group = get_deployment_group_by_name(catalog, lab_and_host(records[0])[0])
        for machine, told in zip(machines, _told(records, group, _places_of(catalog, group))):
            machine['told'] = {**told, 'names': [machine['name']]}
    steps = [Step('delete', str(record.id)) for record in records]
    if not is_bulk and records[0].backend != BACKEND_PROXMOX:
        steps.append(Step('release'))
    return machines, steps


# ---- Launches that are not settled -------------------------------------------

def unsettled_launches() -> List[dict]:
    """Launches that may have left a machine nobody knows of, for staff; the
    oldest first."""
    launches = {}
    for claim in LaunchClaim.query.order_by(LaunchClaim.sent_at, LaunchClaim.vmid):
        entry = json.loads(claim.entry)
        game_id = entry.get('koth_game_id')
        launch = launches.setdefault(claim.deployment_id, {
            'deployment': claim.deployment_id, 'machines': [],
            'place': backend_health.NAMES[claim.backend],
            'owner': claim.student_name if game_id is None else f'koth-{game_id}',
            'lab': claim.template_name.removeprefix(_marker()).rpartition('/')[0],
            'since': _iso_local(datetime.fromtimestamp(claim.sent_at)),
            'last_look': None})
        launch['machines'].append({'vmid': claim.vmid, 'node': entry.get('node')
                                   or backend_health.NAMES[claim.backend]})
    return list(launches.values())
