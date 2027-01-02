"""
Admin routes for managing student groups.

All routes under /admin/groups require an admin session.
"""

import re
import logging
import hashlib
from contextlib import contextmanager

import yaml as pyyaml
from flask import Blueprint, request, jsonify

from ..auth import login_required, admin_required, get_authenticated_user
from ..models import (
    db, KothGame, KothTeam, User, StudentGroup, StudentGroupMember, StudentWhitelist,
)
from ..backends import get_backend
from ..backends.base import BACKEND_PROXMOX, VMRef
from ..proxmox_service import is_vmid_reserved
from ..template_manager import load_template_config
from ..vlan_allocator import (
    _used_tags, allocate_pair, group_vlans_locked, vlan_layout, VlanInUse,
    VlanLayoutStale, VlanPoolExhausted,
)
from .. import launch_claims, network_protection, vm_provisioning
from .vm_creation import (
    _acquire_deploy_lock, _expected_vm_names, _vm_name_prefix, cleanup_vms,
    named_instances, proven_guest,
)
from ..untracked_survivors import pending_survivors

logger = logging.getLogger(__name__)

student_groups_bp = Blueprint('student_groups', __name__)

SLUG_RE = re.compile(r'^[a-z0-9-]+$')

DEPLOY_RUNNING = 'A deploy for group {name!r} is in progress; try again when it finishes'


@contextmanager
def _all_locked(keys):
    """Yield None with the lock of every key held for the block, or the key
    another request holds with none held. The locks are never waited for, so
    holding them while waiting for the admission lock or a VMID lock cannot
    deadlock."""
    held = []
    busy = None
    try:
        for key in keys:
            lock = _acquire_deploy_lock(key)
            if lock is None:
                busy = key
                while held:
                    held.pop().release()
                break
            held.append(lock)
        yield busy
    finally:
        for lock in held:
            lock.release()


@contextmanager
def _deploys_excluded(groups):
    """Keep /create off `groups` ({name: id}) while the block runs.

    Yields None, or the name of a group that is deploying now. /create reads
    its group's VLAN pair under the same lock and uses it until its records
    commit, so a pair that changes, or a group that goes, under this lock is
    never one in use.
    """
    names = {_vm_name_prefix(owning_identifier=name, owner_group_id=group_id): name
             for name, group_id in groups.items()}
    with _all_locked(names) as busy:
        yield names.get(busy)


@contextmanager
def group_rows_held(group_ids):
    """Exclude deleting a group and making it a KOTH team from each other.

    Yields False when another request is doing either to one of the groups.
    Apart from the deploy lock, so a running deploy does not stop a game from
    being created.
    """
    with _all_locked({f'group-row/{group_id}' for group_id in group_ids}) as busy:
        yield busy is None


def _group_response(group):
    """Expand a StudentGroup into a response payload with member count."""
    data = group.to_dict()
    data['member_count'] = len(group.members) if group.members else 0
    return data


@student_groups_bp.route('/admin/groups', methods=['GET'])
@login_required
@admin_required
def list_groups():
    groups = StudentGroup.query.order_by(StudentGroup.name).all()
    return jsonify({'groups': [_group_response(g) for g in groups]})


@student_groups_bp.route('/admin/groups', methods=['POST'])
@login_required
@admin_required
def create_group():
    data = request.get_json(silent=True) or {}
    name = (data.get('name') or '').strip()
    display_name = (data.get('display_name') or '').strip()
    description = (data.get('description') or '').strip() or None
    explicit_entry = data.get('entry_vlan_tag')
    explicit_internal = data.get('internal_vlan_tag')

    if not name or not SLUG_RE.match(name) or len(name) > 100:
        return jsonify({'error': 'name must match [a-z0-9-]+ and be <= 100 chars'}), 400
    if not display_name:
        return jsonify({'error': 'display_name is required'}), 400

    try:
        with group_vlans_locked():
            return _create_group_locked(name, display_name, description,
                                        explicit_entry, explicit_internal)
    except VlanLayoutStale as e:
        return jsonify({'error': str(e)}), 409


def _create_group_locked(name, display_name, description, explicit_entry, explicit_internal):
    if StudentGroup.query.filter_by(name=name).first():
        return jsonify({'error': f'group slug {name!r} already exists'}), 409

    try:
        entry, internal = allocate_pair(
            scope='group',
            explicit_entry=explicit_entry,
            explicit_internal=explicit_internal,
        )
    except (ValueError, VlanInUse) as e:
        return jsonify({'error': str(e)}), 400
    except VlanPoolExhausted as e:
        return jsonify({'error': str(e)}), 409

    creator_id = get_authenticated_user().id
    group = StudentGroup(
        name=name,
        display_name=display_name,
        description=description,
        entry_vlan_tag=entry,
        internal_vlan_tag=internal,
        created_by=creator_id,
    )
    db.session.add(group)
    db.session.commit()
    logger.info("Created StudentGroup %s (VLAN %d/%d) by user_id=%s",
                name, entry, internal, creator_id)
    return jsonify({'group': _group_response(group)}), 201


def _active_vm_count(group_id):
    from ..models import VMRecord
    return VMRecord.query.filter_by(owner_group_id=group_id, destroyed=False).count()


@student_groups_bp.route('/admin/groups/<int:group_id>', methods=['GET'])
@login_required
@admin_required
def get_group(group_id):
    group = db.session.get(StudentGroup, group_id)
    if not group:
        return jsonify({'error': 'group not found'}), 404
    data = _group_response(group)
    data['active_vm_count'] = _active_vm_count(group.id)
    return jsonify({'group': data})


@student_groups_bp.route('/admin/groups/<int:group_id>', methods=['PUT'])
@login_required
@admin_required
def update_group(group_id):
    data = request.get_json(silent=True) or {}
    group = db.session.get(StudentGroup, group_id)
    if not group:
        return jsonify({'error': 'group not found'}), 404
    changes_pair = 'entry_vlan_tag' in data or 'internal_vlan_tag' in data
    with _deploys_excluded({group.name: group.id} if changes_pair else {}) as busy:
        if busy:
            return jsonify({'error': DEPLOY_RUNNING.format(name=busy)}), 409
        if changes_pair:
            refusal = _survivor_refusal(group_id)
            if refusal is not None:
                return refusal
            # An entry imported since the file was read is a record now.
            db.session.rollback()
        try:
            with group_vlans_locked():
                return _update_group_locked(group_id, data)
        except VlanLayoutStale as e:
            return jsonify({'error': str(e)}), 409


def _update_group_locked(group_id, data):
    group = db.session.get(StudentGroup, group_id)
    if not group:
        return jsonify({'error': 'group not found'}), 404

    # slug is immutable — silently ignore any attempt to change it
    if 'display_name' in data:
        if not data['display_name']:
            return jsonify({'error': 'display_name cannot be empty'}), 400
        group.display_name = data['display_name'].strip()
    if 'description' in data:
        group.description = (data['description'] or '').strip() or None

    if 'entry_vlan_tag' in data or 'internal_vlan_tag' in data:
        if _active_vm_count(group.id) > 0:
            return jsonify({
                'error': 'Cannot change VLAN tags while group has active VMs. '
                         'Destroy them first.'
            }), 409
        explicit_entry = data.get('entry_vlan_tag', group.entry_vlan_tag)
        explicit_internal = data.get('internal_vlan_tag', group.internal_vlan_tag)
        try:
            entry, internal = allocate_pair(
                scope='group',
                explicit_entry=explicit_entry,
                explicit_internal=explicit_internal,
                exclude_group_id=group.id,
            )
        except (ValueError, VlanInUse) as e:
            return jsonify({'error': str(e)}), 400
        group.entry_vlan_tag = entry
        group.internal_vlan_tag = internal

    db.session.commit()
    return jsonify({'group': _group_response(group)})


@student_groups_bp.route('/admin/groups/<int:group_id>', methods=['DELETE'])
@login_required
@admin_required
def delete_group(group_id):
    group = db.session.get(StudentGroup, group_id)
    if not group:
        return jsonify({'error': 'group not found'}), 404
    with _deploys_excluded({group.name: group.id}) as busy, \
            group_rows_held([group_id]) as held:
        if busy:
            return jsonify({'error': DEPLOY_RUNNING.format(name=busy)}), 409
        if not held:
            return jsonify({'error': 'This group is already being deleted or is being '
                                     'added to a KOTH game; try again shortly'}), 409
        refusal = _survivor_refusal(group_id)
        if refusal is not None:
            return refusal
        # Decide on rows read under the lock, and after the survivor file: an
        # entry imported since then is one of the records.
        db.session.rollback()
        return _delete_group_locked(group_id)


def _still_being_cleaned_up(machines=''):
    return jsonify({
        'error': ('A failed deploy of this group is still being cleaned up'
                  f'{machines}. The group was not changed; try again in a few minutes.'),
    }), 409


def _survivors_unreadable(group_id):
    logger.exception("survivor files unreadable for group %s", group_id)
    return jsonify({
        'error': ('The failed-deploy survivor files cannot be read, so the owner of '
                  "this group's machines cannot be checked. The group was not changed. The "
                  'portal log names the file; make it readable, then retry.'),
    }), 503


def _survivor_refusal(group_id):
    """The error response while a machine of this group waits in the survivor
    files, or a launch of it is not settled, on any backend; None otherwise.
    Such a machine may still use the group's networks, though no record, and
    perhaps no listing, shows it."""
    unsettled = launch_claims.of_network_owner(owner_group_id=group_id)
    if unsettled:
        return jsonify({
            'error': f'{unsettled} The group was not changed.',
        }), 409
    try:
        machines = [f"{entry['vm_name']} (VMID {entry['vmid']})"
                    for entry in pending_survivors()
                    if entry.get('owner_group_id') == group_id]
    except OSError:
        return _survivors_unreadable(group_id)
    return _still_being_cleaned_up(': ' + ', '.join(machines)) if machines else None


def _split_stranded(candidates, group_id, expected_names):
    """(the group's own, unclear) among guests whose name starts like the
    group's.

    A live record or a pending survivor entry for the VMID says whose a guest
    is; one that is another owner's is in neither list. An entry that only
    shares the name proves nothing, but entries that disagree, or one that
    names no group (a corrupt line), make the guest unclear.
    Without one, the guest is unclear while a create reserves its VMID, and
    the group's when its own notes prove it (proven_guest). If they do not, it
    is unclear when the catalog has its name, or when the name starts like
    another group's too: group and machine names both may hold hyphens, and a
    lab since dropped from the catalog may have made it. Any other guest is
    left alone. Raises OSError when the survivor files cannot be read.
    """
    from ..models import VMRecord
    # A create releases its reservation, and recovery drops a survivor entry,
    # only after the record committed; with the records read last, one of the
    # reads sees the guest's owner.
    reserved = {vm['vmid'] for vm in candidates if is_vmid_reserved(vm['vmid'])}
    pending = pending_survivors()
    db.session.rollback()
    recorded = dict(db.session.query(VMRecord.vmid, VMRecord.owner_group_id).filter(
        VMRecord.vmid.in_([vm['vmid'] for vm in candidates]),
        VMRecord.destroyed == False))  # noqa: E712
    other_prefixes = tuple(
        _vm_name_prefix(owning_identifier=slug, owner_group_id=other_id)
        for other_id, slug in db.session.query(StudentGroup.id, StudentGroup.name)
        .filter(StudentGroup.id != group_id))
    own, unclear = [], []
    for vm in candidates:
        proven = {entry.get('owner_group_id') for entry in pending
                  if entry.get('vmid') == vm['vmid']}
        if vm['vmid'] in recorded:
            proven.add(recorded[vm['vmid']])
        claimed = proven | {entry.get('owner_group_id') for entry in pending
                            if entry.get('vm_name') == vm['name']}
        if len(claimed) > 1 or None in claimed:
            unclear.append(vm)
        elif proven:
            if proven == {group_id}:
                own.append(vm)
        elif vm['vmid'] in reserved or claimed - {group_id}:
            unclear.append(vm)
        elif proven_guest(vm, lambda record: record.owner_group_id == group_id):
            own.append(vm)
        elif vm['name'].startswith(other_prefixes) or vm['name'] in expected_names:
            unclear.append(vm)
    return own, unclear


def _koth_games_of(group_id):
    """The KOTH games this group is a team in, named for an error; '' if none."""
    games = (db.session.query(KothGame.id, KothGame.name)
             .join(KothTeam, KothTeam.game_id == KothGame.id)
             .filter(KothTeam.student_group_id == group_id)
             .order_by(KothGame.id).all())
    return ', '.join(f'{name!r} (id {game_id})' for game_id, name in games)


def _delete_group_locked(group_id):
    from ..models import VMRecord
    from datetime import datetime

    group = db.session.get(StudentGroup, group_id)
    if not group:
        return jsonify({'error': 'group not found'}), 404
    group_name = group.name

    # The database refuses to delete a group a KOTH team points at, so say so
    # before anything is destroyed.
    games = _koth_games_of(group_id)
    if games:
        return jsonify({
            'error': (f'Group {group_name!r} is a team in KOTH game {games}; '
                      'delete the game first. Nothing was changed.'),
        }), 409

    def owns(record):
        return record.owner_group_id == group_id

    # Collect everything we'd need to destroy: live VMRecords AND any
    # Proxmox VMs matching this group's name prefix that have no live
    # record (orphans from a prior failed-deploy cleanup race or a SIGTERM'd
    # worker — gating on active_count alone would miss those and let us
    # delete the group row while leaving artifacts in Proxmox forever).
    #
    # Plain values, not the objects: each rollback and commit below expires
    # those, and one whose row another request retired would then raise.
    active = [{
        'vmid': vm.vmid, 'node': vm.node, 'vm_type': vm.vm_type,
        'vm_name': vm.vm_name, 'template_name': vm.template_name,
        'db_record_id': vm.id, 'backend': vm.backend,
        'provider_id': vm.provider_id, 'deployment_id': vm.deployment_id,
        'network_slot': vm.network_slot,
    } for vm in VMRecord.query.filter_by(owner_group_id=group_id, destroyed=False)]
    known = {(vm['vmid'], vm['node']) for vm in active}
    expected_names = {vm['vm_name'] for vm in active}
    try:
        configured_templates = [
            template
            for deployment_group in load_template_config().get(
                'deployment_groups', [])
            for template in deployment_group.get('templates', [])
        ]
        expected_names.update(_expected_vm_names(
            configured_templates,
            owning_identifier=group_name,
            owner_group_id=group_id,
        ))
    except Exception:
        # A config outage must not turn a prefix into an ownership boundary.
        # Known VMRecord names remain safe to cascade; unknown orphans wait
        # for an operator rather than risking another group's VMs.
        logger.exception(
            "delete_group: could not build exact VM-name inventory for %s",
            group_name)
    candidates = []
    try:
        # Group labs on a cloud are all tracked by record; the prefix sweep
        # recovers Proxmox clones whose record never landed.
        candidates = [
            vm for vm in named_instances(get_backend(BACKEND_PROXMOX),
                                         f"group-{group_name}-")
            if (vm['vmid'], vm['node']) not in known]
    except Exception:
        logger.exception(
            "delete_group: name-prefix sweep failed for group %s "
            "(continuing with VMRecord-known VMs only)", group_name)
    stranded, unclear = [], []
    if candidates:
        try:
            stranded, unclear = _split_stranded(candidates, group_id, expected_names)
        except OSError:
            return _survivors_unreadable(group_id)
    if unclear:
        names = ', '.join(f"{vm['name']} (VMID {vm['vmid']} on {vm['node']})"
                          for vm in unclear)
        return jsonify({
            'error': (f'Cannot tell which group owns {names}. Nothing was changed. '
                      'If a deploy is running or has just failed, retry in a few '
                      'minutes. Otherwise compare the VLAN tags of its network '
                      "devices in Proxmox with each group's VLANs to find the owner, "
                      'remove the machine in Proxmox once nobody needs it, then retry.'),
        }), 409

    total_to_destroy = len(active) + len(stranded)
    confirm = request.args.get('confirm_destroy', '').lower() in ('1', 'true', 'yes')

    if total_to_destroy > 0 and not confirm:
        return jsonify({
            'error': ('Group has active VMs (or Proxmox orphans). '
                      'Pass ?confirm_destroy=1 to cascade-destroy.'),
            'active_vm_count': len(active),
            'stranded_vm_count': len(stranded),
        }), 409

    if total_to_destroy > 0:
        # `vm_type` is required by cleanup_vms — the previous payload omitted
        # it, causing a per-VM KeyError that was silently swallowed and left
        # every VM as a Proxmox orphan while the DB was wiped.
        cleanup_payload = list(active)
        for vm in stranded:
            cleanup_payload.append({
                'vmid': vm['vmid'], 'node': vm['node'],
                'vm_type': vm['vm_type'], 'vm_name': vm.get('name'),
                'template_name': None, 'db_record_id': None,
            })

        try:
            destroyed = cleanup_vms(cleanup_payload, owns=owns)
        except Exception as e:
            logger.exception("Failed to cascade-destroy VMs for group %s", group_name)
            return jsonify({'error': f'Destroy failed: {e}'}), 500

        # Only mark records destroyed for vmids their backend actually
        # destroyed. Anything it refused (e.g. lock conflict) stays as-is so
        # a retry can pick it up.
        retired = []
        for item in active:
            if item['vmid'] not in destroyed:
                continue
            vm = db.session.get(VMRecord, item['db_record_id'],
                                populate_existing=True)
            if vm is not None and not vm.destroyed:
                vm.destroyed = True
                vm.destroyed_at = datetime.now()
                retired.append(VMRef.from_record(vm))
        db.session.commit()
        # After the commit: the group's last records free their deployment
        # and slot networks.
        for ref in retired:
            vm_provisioning.after_record_retired(ref)

        # Failure check covers BOTH active and stranded — a stranded VM that
        # Proxmox refused to destroy is just as much an orphan blocker as
        # an active one.
        attempted_vmids = [item['vmid'] for item in cleanup_payload]
        failed_vmids = [vmid for vmid in attempted_vmids if vmid not in destroyed]
        if failed_vmids:
            logger.error(
                "delete_group: %d VM(s) could not be destroyed for group %s: %s — "
                "group row left in place for retry",
                len(failed_vmids), group_name, failed_vmids)
            return jsonify({
                'error': (f"Cascade destroy partially failed: "
                          f"{len(failed_vmids)} VM(s) could not be destroyed "
                          f"in Proxmox (vmids: {failed_vmids}). The group "
                          f"row was preserved so you can retry."),
                'failed_vmids': failed_vmids,
            }), 500

    # The teardown may have taken minutes, so check again.
    refusal = _survivor_refusal(group_id)
    if refusal is not None:
        return refusal
    # Lock the row first: on MySQL a team insert holds it until its commit, so
    # the check after it sees that team.
    db.session.rollback()
    group = db.session.get(StudentGroup, group_id, with_for_update=True)
    games = _koth_games_of(group_id)
    if games:
        db.session.rollback()
        return jsonify({
            'error': (f'Group {group_name!r} became a team in KOTH game {games} '
                      'meanwhile, so the group was kept; its machines are already '
                      'destroyed. Delete the game first, then retry.'),
        }), 409
    if _active_vm_count(group_id):
        # A survivor imported since the first check is a live record now.
        db.session.rollback()
        return _still_being_cleaned_up()
    # What the foreign key does by itself where a migration created it, but
    # not on a database first created by an earlier release's models.
    VMRecord.query.filter_by(owner_group_id=group_id).update(
        {'owner_group_id': None}, synchronize_session=False)
    db.session.delete(group)
    db.session.commit()
    return jsonify({
        'deleted': True,
        'active_vms_destroyed': len(active),
        'stranded_vms_destroyed': len(stranded),
    })


@student_groups_bp.route('/admin/groups/<int:group_id>/members', methods=['POST'])
@login_required
@admin_required
def add_member(group_id):
    group = db.session.get(StudentGroup, group_id)
    if not group:
        return jsonify({'error': 'group not found'}), 404
    data = request.get_json(silent=True) or {}
    login_id = (data.get('login_id') or '').strip().lower()
    if not login_id:
        return jsonify({'error': 'login_id required'}), 400
    user = User.query.filter_by(login_id=login_id).first()
    if not user:
        return jsonify({'error': f'no user with login_id={login_id!r}'}), 404
    existing = StudentGroupMember.query.filter_by(user_id=user.id).first()
    if existing:
        if existing.group_id == group.id:
            return jsonify({'error': 'user is already a member of this group'}), 409
        return jsonify({
            'error': f'user is already in group id={existing.group_id}; remove first',
        }), 409
    adder_id = get_authenticated_user().id
    m = StudentGroupMember(group_id=group.id, user_id=user.id, added_by=adder_id)
    db.session.add(m)
    db.session.commit()
    return jsonify({'member': m.to_dict()}), 201


@student_groups_bp.route('/admin/groups/<int:group_id>/members/<int:user_id>', methods=['DELETE'])
@login_required
@admin_required
def remove_member(group_id, user_id):
    group = db.session.get(StudentGroup, group_id)
    if not group:
        return jsonify({'error': 'group not found'}), 404
    member = StudentGroupMember.query.filter_by(
        group_id=group.id, user_id=user_id,
    ).first()
    if not member:
        return jsonify({'error': 'not a member'}), 404
    confirm = request.args.get('confirm_revoke', '').lower() in ('1', 'true', 'yes')
    active_count = _active_vm_count(group.id)
    if active_count > 0 and not confirm:
        return jsonify({
            'error': ('Group has active VMs; removing this member will revoke '
                      'their access. Pass ?confirm_revoke=1 to proceed.'),
            'active_vm_count': active_count,
        }), 409
    db.session.delete(member)
    db.session.commit()
    return jsonify({'removed': True})


@student_groups_bp.route('/admin/groups/<int:group_id>/members', methods=['GET'])
@login_required
@admin_required
def list_members(group_id):
    group = db.session.get(StudentGroup, group_id)
    if not group:
        return jsonify({'error': 'group not found'}), 404
    return jsonify({'members': [m.to_dict() for m in group.members]})


def _parse_groups_yaml(raw_bytes):
    """Parse the uploaded YAML file to a list[dict]. Raise ValueError on bad shape."""
    try:
        doc = pyyaml.safe_load(raw_bytes)
    except pyyaml.YAMLError as e:
        raise ValueError(f'YAML parse error: {e}')
    if not isinstance(doc, dict):
        raise ValueError('top-level must be a mapping with a "groups" key')
    groups = doc.get('groups')
    if not isinstance(groups, list):
        raise ValueError('"groups" must be a list')
    return groups


def _plan_members(name, members, current_ids, warnings):
    desired = {}
    for login in members:
        login_id = login.lower()
        user = db.session.query(User.id, User.disabled).filter_by(login_id=login_id).first()
        if user is None:
            if db.session.query(StudentWhitelist.id).filter_by(login_id=login_id).first():
                warning = 'is on the roster but has not registered; import again after registration'
            else:
                warning = 'is not a user or whitelisted student'
        elif user.disabled:
            warning = 'has a disabled account; the import does not add or move disabled accounts'
            if user.id in current_ids:
                desired[user.id] = login
        else:
            desired[user.id] = login
            continue
        warnings.append(f'group {name!r}: login {login!r} {warning}')
    return desired


def _renumbered_groups(groups_from_yaml):
    """{name: id} of the existing groups whose VLAN pair the file changes."""
    current = {group.name: group for group in StudentGroup.query}
    renumbered = {}
    for entry in groups_from_yaml:
        group = current.get((entry.get('name') or '').strip())
        pair = (entry.get('entry_vlan_tag'), entry.get('internal_vlan_tag'))
        if (group is not None and pair != (None, None)
                and pair != (group.entry_vlan_tag, group.internal_vlan_tag)):
            renumbered[group.name] = group.id
    return renumbered


def _build_plan(groups_from_yaml):
    """
    Build a diff plan between desired-state (YAML) and current-state (DB).

    Returns (plan_dict, errors_list, warnings_list).
    """
    errors = []
    warnings = []
    plan = {
        'groups_to_add': [],
        'groups_to_update': [],
        'members_to_set_by_group': {},
        'member_ids_to_set_by_group': {},
        'vlan_allocations': {},
    }

    # Detect duplicate members across groups in the YAML
    login_to_groups = {}
    for g in groups_from_yaml:
        for login in (g.get('members') or []):
            login_to_groups.setdefault(login.lower(), []).append(g.get('name'))
    for login, gnames in login_to_groups.items():
        if len(gnames) > 1:
            errors.append(
                f'user {login!r} appears in multiple groups in the YAML: {gnames}'
            )

    used = _used_tags()
    reserved = set()
    protected = network_protection.protected_tags()
    existing_groups = {group.name: group for group in StudentGroup.query}

    def _alloc(band, *, entry=False):
        for tag in range(band.first, band.last + 1):
            if tag not in used and tag not in reserved and not (entry and tag in protected):
                reserved.add(tag)
                return tag
        return None

    layout = vlan_layout()
    entry_band, internal_band = layout.group_entry, layout.group_internal

    for g in groups_from_yaml:
        name = (g.get('name') or '').strip()
        display_name = (g.get('display_name') or '').strip()
        members = g.get('members') or []
        explicit_entry = g.get('entry_vlan_tag')
        explicit_internal = g.get('internal_vlan_tag')

        if not name or not SLUG_RE.match(name) or len(name) > 100:
            errors.append(f'group {name!r}: slug must match [a-z0-9-]+ and <= 100 chars')
            continue
        if not display_name:
            errors.append(f'group {name!r}: display_name is required')
            continue

        existing = existing_groups.get(name)
        current_pair = (existing.entry_vlan_tag, existing.internal_vlan_tag) if existing else ()
        if explicit_entry is not None or explicit_internal is not None:
            if explicit_entry is None or explicit_internal is None:
                errors.append(f'group {name!r}: must set both entry_vlan_tag and internal_vlan_tag or neither')
                continue
            try:
                entry, internal = allocate_pair(
                    scope='group',
                    explicit_entry=explicit_entry,
                    explicit_internal=explicit_internal,
                    exclude_group_id=existing.id if existing else None,
                )
            except (ValueError, VlanInUse) as e:
                errors.append(f'group {name!r}: {e}')
                continue
            # The allocator checks database records, not other groups in this file.
            for tag, label, band in ((entry, 'entry_vlan_tag', entry_band),
                                     (internal, 'internal_vlan_tag', internal_band)):
                if tag in reserved:
                    errors.append(f'group {name!r}: {label}={tag} is already reserved in this import')
                elif tag not in band:
                    warnings.append(f'group {name!r}: {label}={tag} is outside the configured group pool')
            reserved.update((entry, internal))
        elif existing:
            entry, internal = current_pair
        else:
            entry = _alloc(entry_band, entry=True)
            internal = _alloc(internal_band)
            if entry is None or internal is None:
                errors.append(f'group {name!r}: VLAN pool exhausted')
                continue

        plan['vlan_allocations'][name] = (entry, internal)
        current_ids = {member.user_id for member in existing.members} if existing else set()
        desired_members = _plan_members(name, members, current_ids, warnings)
        plan['members_to_set_by_group'][name] = list(desired_members.values())
        desired_ids = desired_members.keys()
        membership_changed = current_ids != desired_ids
        if membership_changed:
            plan['member_ids_to_set_by_group'][name] = desired_ids

        description = g.get('description')
        if description is not None:
            description = str(description)
        group_data = {
            'name': name, 'display_name': display_name, 'description': description,
            'entry_vlan_tag': entry, 'internal_vlan_tag': internal,
        }
        if not existing:
            plan['groups_to_add'].append(group_data)
        elif (current_pair != (entry, internal) or existing.display_name != display_name
              or existing.description != description or membership_changed):
            plan['groups_to_update'].append({'id': existing.id, **group_data})

    return plan, errors, warnings


@student_groups_bp.route('/admin/groups/yaml/preview', methods=['POST'])
@login_required
@admin_required
def preview_yaml():
    file = request.files.get('file')
    if not file:
        return jsonify({'error': 'multipart field "file" required'}), 400
    raw = file.read()
    try:
        groups = _parse_groups_yaml(raw)
    except ValueError as e:
        return jsonify({'error': str(e)}), 400

    plan, errors, warnings = _build_plan(groups)

    token = hashlib.sha256(raw).hexdigest()
    return jsonify({
        'plan_token': token,
        'diff': {
            'groups_to_add': plan['groups_to_add'],
            'groups_to_update': plan['groups_to_update'],
            'members_to_set_by_group': plan['members_to_set_by_group'],
            'vlan_allocations': plan['vlan_allocations'],
        },
        'errors': errors,
        'warnings': warnings,
    })


@student_groups_bp.route('/admin/groups/yaml/apply', methods=['POST'])
@login_required
@admin_required
def apply_yaml():
    file = request.files.get('file')
    plan_token = request.form.get('plan_token', '')
    if not file:
        return jsonify({'error': 'multipart field "file" required'}), 400
    raw = file.read()
    expected = hashlib.sha256(raw).hexdigest()
    if plan_token != expected:
        return jsonify({
            'error': 'plan_token does not match file hash; re-run preview',
        }), 409

    try:
        groups = _parse_groups_yaml(raw)
    except ValueError as e:
        return jsonify({'error': str(e)}), 400

    renumbered = _renumbered_groups(groups)
    with _deploys_excluded(renumbered) as busy:
        if busy:
            return jsonify({'error': DEPLOY_RUNNING.format(name=busy)}), 409
        for group_id in renumbered.values():
            refusal = _survivor_refusal(group_id)
            if refusal is not None:
                return refusal
        # An entry imported since the file was read is a record now.
        db.session.rollback()
        try:
            with group_vlans_locked():
                return _apply_plan_locked(groups, renumbered)
        except VlanLayoutStale as e:
            return jsonify({'error': str(e)}), 409


def _apply_plan_locked(groups, renumbered):
    """Apply the import. `renumbered` names the groups whose deploys the
    caller excluded, the only ones whose VLAN pair may change."""
    plan, errors, warnings = _build_plan(groups)
    if errors:
        return jsonify({'errors': errors, 'warnings': warnings}), 400

    created = []
    updated = []
    group_ids = {}
    actor_id = get_authenticated_user().id

    for entry in plan['groups_to_add']:
        g = StudentGroup(
            name=entry['name'],
            display_name=entry['display_name'],
            description=entry['description'],
            entry_vlan_tag=entry['entry_vlan_tag'],
            internal_vlan_tag=entry['internal_vlan_tag'],
            created_by=actor_id,
        )
        db.session.add(g)
        db.session.flush()
        created.append(g.name)
        group_ids[g.name] = g.id

    for entry in plan['groups_to_update']:
        g = db.session.get(StudentGroup, entry['id'])
        g.display_name = entry['display_name']
        g.description = entry['description']
        if (g.entry_vlan_tag != entry['entry_vlan_tag']
                or g.internal_vlan_tag != entry['internal_vlan_tag']):
            if g.name not in renumbered:
                db.session.rollback()
                return jsonify({
                    'error': f"group {entry['name']!r}: its VLANs changed meanwhile; re-run preview",
                }), 409
            if _active_vm_count(g.id) > 0:
                db.session.rollback()
                return jsonify({
                    'error': f"group {g.name!r}: cannot change VLANs while active VMs exist",
                }), 409
            g.entry_vlan_tag = entry['entry_vlan_tag']
            g.internal_vlan_tag = entry['internal_vlan_tag']
        updated.append(g.name)
        group_ids[g.name] = g.id

    for group_name, desired_ids in plan['member_ids_to_set_by_group'].items():
        _apply_members(group_ids[group_name], desired_ids, actor_id)

    if created or updated:
        db.session.commit()
    return jsonify({
        'created': created,
        'updated': updated,
        'warnings': warnings,
    })


def _apply_members(group_id, desired_ids, actor_id):
    current_ids = set()
    for member in StudentGroupMember.query.filter_by(group_id=group_id):
        if member.user_id not in desired_ids:
            db.session.delete(member)
        else:
            current_ids.add(member.user_id)
    for user_id in desired_ids - current_ids:
        existing = StudentGroupMember.query.filter_by(user_id=user_id).first()
        if existing:
            db.session.delete(existing)
            db.session.flush()
        db.session.add(StudentGroupMember(group_id=group_id, user_id=user_id, added_by=actor_id))
