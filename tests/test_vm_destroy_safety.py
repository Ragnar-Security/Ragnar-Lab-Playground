"""Regression tests for VM destruction safety.

Proxmox itself is mocked only at the ``ProxmoxAPI`` boundary.  These tests
assert on the caller-visible terminal state: a live VM remains tracked, while
cleanup continues past a timed-out sibling.
"""

from contextlib import contextmanager
import threading
from unittest.mock import MagicMock, patch
import app.tasks as vm_tasks
from datetime import datetime, timedelta


import pytest
from proxmoxer.core import ResourceException

from app.backends.base import BackendError, DestroyPolicy, VMRef
from app.backends.proxmox import ProxmoxBackend
from app.routes.vm_creation import cleanup_vms
from app.models import KothBox, KothGame, User, VMRecord, db
from app import proxmox_service
from app.proxmox_service import reset_cluster_vm_index


# The deployment that the notes of every guest here name.
LAUNCH = "d" * 32


def _proxmox_with_qemu_endpoints(mock_api, vmids, *, names=None):
    proxmox = MagicMock()
    mock_api.return_value = proxmox
    # The cluster answers: a delete that fails here is not an outage.
    proxmox.nodes.get.return_value = [{"node": "pve", "status": "online"}]
    endpoints = {vmid: MagicMock() for vmid in vmids}
    names = names or {}
    for vmid, endpoint in endpoints.items():
        endpoint.status.stop.post.return_value = f"stop-{vmid}"
        endpoint.config.get.return_value = {
            "name": names.get(vmid, f"vm-{vmid}"), "vmgenid": "g1",
            "description": f"Expires: 2030-01-01T00:00:00\nDeployment: {LAUNCH} g1"}
    proxmox.nodes.return_value.qemu.side_effect = lambda vmid: endpoints[vmid]
    proxmox.cluster.resources.get.return_value = [
        {"vmid": vmid, "name": names.get(vmid, f"vm-{vmid}"),
         "node": "pve", "type": "qemu", "status": "running"}
        for vmid in vmids
    ]
    reset_cluster_vm_index()
    return proxmox, endpoints


@patch("app.proxmox_service.ProxmoxAPI")
@patch("app.proxmox_service.wait_for_proxmox_task")
def test_cleanup_does_not_treat_vmid_containing_404_as_missing(mock_wait, mock_api):
    """A live VM 10404 that rejects destroy must not be reported destroyed."""
    _, endpoints = _proxmox_with_qemu_endpoints(mock_api, [10404])
    endpoints[10404].delete.side_effect = ResourceException(
        500, "Internal Server Error", "VM 10404 is running - destroy failed"
    )
    mock_wait.return_value = {"success": True, "status": "stopped"}

    destroyed = cleanup_vms([
        {"vmid": 10404, "node": "pve", "vm_type": "qemu",
         "vm_name": "vm-10404", "deployment_id": LAUNCH},
    ])

    assert destroyed == set(), "live VM 10404 must remain tracked after destroy refusal"


@patch("app.proxmox_service.ProxmoxAPI")
@patch("app.proxmox_service.wait_for_proxmox_task")
def test_cleanup_continues_after_delete_task_timeout(mock_wait, mock_api):
    """One timed-out delete task must not prevent later VMs being destroyed."""
    _, endpoints = _proxmox_with_qemu_endpoints(mock_api, [100, 101])
    endpoints[100].delete.return_value = "delete-100"
    endpoints[101].delete.return_value = "delete-101"

    def wait_result(_proxmox, _node, upid, **_kwargs):
        if upid == "delete-100":
            raise TimeoutError("delete-100 timed out")
        return {"success": True, "status": "stopped"}

    mock_wait.side_effect = wait_result

    try:
        destroyed = cleanup_vms([
            {"vmid": 100, "node": "pve", "vm_type": "qemu",
             "vm_name": "vm-100", "deployment_id": LAUNCH},
            {"vmid": 101, "node": "pve", "vm_type": "qemu",
             "vm_name": "vm-101", "deployment_id": LAUNCH},
        ])
    except TimeoutError as exc:
        raise AssertionError("cleanup must continue after a per-VM timeout") from exc

    assert destroyed == {101}


def _student_with_vm(app, *, vmid=100):
    with app.app_context():
        student = User(login_id="student", full_name="Student")
        student.set_password("studentpass")
        db.session.add(student)
        db.session.flush()
        vm = VMRecord(
            vmid=vmid,
            vm_name=f"student-student-vm-{vmid}",
            vm_type="qemu",
            node="pve",
            template_name="homework/vm",
            student_name="student",
            created_by_user_id=student.id,
            expires_at=datetime.now() + timedelta(hours=1),
        )
        db.session.add(vm)
        db.session.commit()
        return vm.id


def _login_student(client):
    response = client.post(
        "/auth/login",
        json={"login_id": "student", "password": "studentpass"},
    )
    assert response.status_code == 200


@patch("app.proxmox_service.ProxmoxAPI")
@patch("app.proxmox_service.wait_for_proxmox_task")
def test_destroy_keeps_record_when_async_delete_task_fails(
        mock_wait, mock_api, app, client):
    """An accepted delete UPID is not success until exitstatus is OK."""
    vm_id = _student_with_vm(app)
    _login_student(client)
    _, endpoints = _proxmox_with_qemu_endpoints(
        mock_api, [100], names={100: "student-student-vm-100"})
    endpoints[100].delete.return_value = "delete-100"

    def wait_result(_proxmox, _node, upid, **_kwargs):
        if upid == "delete-100":
            return {"success": False, "status": "stopped", "error": "locked"}
        return {"success": True, "status": "stopped"}

    mock_wait.side_effect = wait_result

    response = client.post("/destroy", data={"deployment_group": "homework"})

    assert response.get_json()["success"] is False
    with app.app_context():
        assert db.session.get(VMRecord, vm_id) is not None, (
            "failed asynchronous destroy must leave the VM tracked"
        )


@patch("app.proxmox_service.ProxmoxAPI")
@patch("app.proxmox_service.wait_for_proxmox_task")
def test_destroy_keeps_live_vmid_10404_after_submit_failure(
        mock_wait, mock_api, app, client):
    """Digits in a live VMID must not masquerade as an HTTP 404."""
    vm_id = _student_with_vm(app, vmid=10404)
    _login_student(client)
    _, endpoints = _proxmox_with_qemu_endpoints(
        mock_api, [10404], names={10404: "student-student-vm-10404"})
    endpoints[10404].delete.side_effect = ResourceException(
        500, "Internal Server Error", "VM 10404 is running - destroy failed"
    )
    mock_wait.return_value = {"success": True, "status": "stopped"}

    response = client.post("/destroy", data={"deployment_group": "homework"})

    assert response.get_json()["success"] is False
    with app.app_context():
        assert db.session.get(VMRecord, vm_id) is not None, (
            "live VM 10404 must remain tracked after destroy refusal"
        )


@patch("app.proxmox_service.ProxmoxAPI")
def test_destroy_keeps_config_error_record_when_force_delete_fails(
        mock_api, app, client):
    """A failed force-delete of a listed VM must preserve its record."""
    vm_id = _student_with_vm(app)
    _login_student(client)
    proxmox, endpoints = _proxmox_with_qemu_endpoints(mock_api, [100])
    endpoints[100].config.get.side_effect = ResourceException(
        500, "Internal Server Error", "configuration file does not exist"
    )
    endpoints[100].delete.side_effect = ResourceException(
        500, "Internal Server Error", "permission denied"
    )
    proxmox.cluster.resources.get.return_value = [
        {"vmid": 100, "name": "student-student-vm-100",
         "node": "pve", "type": "qemu", "status": "unknown"},
    ]
    reset_cluster_vm_index()

    response = client.post("/destroy", data={"deployment_group": "homework"})

    assert response.get_json()["success"] is False
    with app.app_context():
        assert db.session.get(VMRecord, vm_id) is not None, (
            "failed force-delete must leave the VM tracked"
        )


@patch("app.proxmox_service.ProxmoxAPI")
def test_destroy_keeps_listed_config_error_on_not_found_force_response(
        mock_api, app, client):
    """A listed VM stays tracked even if force-delete says it does not exist."""
    vm_id = _student_with_vm(app)
    _login_student(client)
    proxmox, endpoints = _proxmox_with_qemu_endpoints(mock_api, [100])
    endpoints[100].config.get.side_effect = ResourceException(
        500, "Internal Server Error", "configuration file does not exist"
    )
    endpoints[100].delete.side_effect = ResourceException(
        500, "Internal Server Error", "VM 100 does not exist"
    )
    proxmox.cluster.resources.get.return_value = [
        {"vmid": 100, "name": "student-student-vm-100",
         "node": "pve", "type": "qemu", "status": "unknown"},
    ]
    reset_cluster_vm_index()

    response = client.post("/destroy", data={"deployment_group": "homework"})

    assert response.get_json()["success"] is False
    with app.app_context():
        assert db.session.get(VMRecord, vm_id) is not None, (
            "cluster-listed VM must survive ambiguous force-delete response"
        )


def _admin_with_vm(app, *, vmid=100, koth=False):
    with app.app_context():
        admin = User(login_id="admin", full_name="Admin", is_admin=True)
        admin.set_password("adminpass")
        db.session.add(admin)
        db.session.flush()
        game = None
        if koth:
            game = KothGame(
                name="Game",
                deployment_group_name="koth-lab",
                entry_vlan_tag=300,
                internal_vlan_tag=400,
            )
            db.session.add(game)
            db.session.flush()
        vm = VMRecord(
            vmid=vmid,
            vm_name=f"vm-{vmid}",
            vm_type="qemu",
            node="pve",
            template_name="homework/vm",
            student_name="student",
            created_by_user_id=admin.id,
            koth_game_id=game.id if game else None,
            expires_at=datetime.now() + timedelta(hours=1),
        )
        db.session.add(vm)
        db.session.flush()
        box = None
        if game:
            box = KothBox(game_id=game.id, vm_record_id=vm.id, name="box")
            db.session.add(box)
        db.session.commit()
        return vm.id, box.id if box else None


def _login_admin(client):
    response = client.post(
        "/auth/login",
        json={"login_id": "admin", "password": "adminpass"},
    )
    assert response.status_code == 200


def _set_task_results(proxmox, results):
    def task_for(upid):
        task = MagicMock()
        task.status.get.return_value = results.get(
            upid, {"status": "stopped", "exitstatus": "OK"})
        return task

    proxmox.nodes.return_value.tasks.side_effect = task_for


@patch("app.proxmox_service.ProxmoxAPI")
def test_destroy_marks_koth_record_destroyed_instead_of_deleting(
        mock_api, app, client):
    """The regular destroy route must preserve KothBox VM history."""
    vm_id, box_id = _admin_with_vm(app, koth=True)
    _login_admin(client)
    proxmox, endpoints = _proxmox_with_qemu_endpoints(mock_api, [100])
    endpoints[100].delete.return_value = "delete-100"
    _set_task_results(proxmox, {
        "stop-100": {"status": "stopped", "exitstatus": "OK"},
        "delete-100": {"status": "stopped", "exitstatus": "OK"},
    })

    response = client.post(
        "/destroy",
        data={"deployment_group": "homework", "student_name": "student"},
    )

    assert response.get_json()["success"] is True
    with app.app_context():
        vm = db.session.get(VMRecord, vm_id)
        box = db.session.get(KothBox, box_id)
        assert vm is not None and vm.destroyed is True
        assert box.vm_record_id == vm_id


@patch("app.proxmox_service.ProxmoxAPI")
def test_bulk_destroy_keeps_record_when_delete_task_fails(
        mock_api, app, client):
    """Bulk destroy must await the delete task before dropping a record."""
    vm_id, _ = _admin_with_vm(app)
    _login_admin(client)
    proxmox, endpoints = _proxmox_with_qemu_endpoints(mock_api, [100])
    endpoints[100].delete.return_value = "delete-100"
    _set_task_results(proxmox, {
        "stop-100": {"status": "stopped", "exitstatus": "OK"},
        "delete-100": {
            "status": "stopped", "exitstatus": "locked",
        },
    })

    response = client.post("/admin/bulk-destroy", json={"vm_ids": [vm_id]})

    assert response.get_json()["destroyed"] == 0
    with app.app_context():
        assert db.session.get(VMRecord, vm_id) is not None, (
            "failed asynchronous bulk destroy must leave the VM tracked"
        )


@patch("app.proxmox_service.ProxmoxAPI")
def test_bulk_destroy_keeps_live_vmid_10404(mock_api, app, client):
    """A VMID containing 404 is not evidence that the live VM is gone."""
    vm_id, _ = _admin_with_vm(app, vmid=10404)
    _login_admin(client)
    proxmox, endpoints = _proxmox_with_qemu_endpoints(mock_api, [10404])
    endpoints[10404].delete.side_effect = ResourceException(
        500, "Internal Server Error", "VM 10404 is running - destroy failed"
    )
    _set_task_results(proxmox, {
        "stop-10404": {"status": "stopped", "exitstatus": "OK"},
    })

    response = client.post("/admin/bulk-destroy", json={"vm_ids": [vm_id]})

    assert response.get_json()["destroyed"] == 0
    with app.app_context():
        assert db.session.get(VMRecord, vm_id) is not None


@patch("app.proxmox_service.ProxmoxAPI")
def test_bulk_destroy_marks_koth_record_destroyed_instead_of_deleting(
        mock_api, app, client):
    """Successful KOTH cleanup must preserve the KothBox foreign key."""
    vm_id, box_id = _admin_with_vm(app, koth=True)
    _login_admin(client)
    proxmox, endpoints = _proxmox_with_qemu_endpoints(mock_api, [100])
    endpoints[100].delete.return_value = "delete-100"
    _set_task_results(proxmox, {
        "stop-100": {"status": "stopped", "exitstatus": "OK"},
        "delete-100": {"status": "stopped", "exitstatus": "OK"},
    })

    response = client.post("/admin/bulk-destroy", json={"vm_ids": [vm_id]})

    assert response.get_json()["destroyed"] == 1
    with app.app_context():
        vm = db.session.get(VMRecord, vm_id)
        box = db.session.get(KothBox, box_id)
        assert vm is not None and vm.destroyed is True
        assert vm.destroyed_at is not None
        assert box.vm_record_id == vm_id


@patch("app.proxmox_service.ProxmoxAPI")
def test_bulk_destroy_skips_already_destroyed_record(mock_api, app, client):
    """A stale admin request must not delete a new VM that reused the VMID."""
    vm_id, _ = _admin_with_vm(app, koth=True)
    _login_admin(client)
    proxmox, endpoints = _proxmox_with_qemu_endpoints(mock_api, [100])
    endpoints[100].delete.side_effect = AssertionError(
        "already-destroyed record reached Proxmox delete")
    with app.app_context():
        vm = db.session.get(VMRecord, vm_id)
        vm.destroyed = True
        vm.destroyed_at = datetime.now()
        db.session.commit()

    response = client.post("/admin/bulk-destroy", json={"vm_ids": [vm_id]})

    assert response.get_json()["destroyed"] == 0
    endpoints[100].status.stop.post.assert_not_called()
    endpoints[100].delete.assert_not_called()


@pytest.fixture(autouse=True)
def _stop_test_scorer():
    from app import koth_scorer

    koth_scorer.stop_scheduler()
    yield
    koth_scorer.stop_scheduler()


class _StopExpiryLoop(BaseException):
    pass


def _run_one_expiry_cycle(app):
    minute_sleeps = 0

    def fake_sleep(seconds):
        nonlocal minute_sleeps
        if seconds == 60:
            minute_sleeps += 1
            if minute_sleeps == 2:
                raise _StopExpiryLoop

    with patch("app.tasks.time.sleep", side_effect=fake_sleep):
        try:
            vm_tasks.check_and_destroy_expired_vms(app)
        except _StopExpiryLoop:
            pass


def _expired_vm(app, *, retry_count=0, koth=False):
    vm_id, box_id = _admin_with_vm(app, koth=koth)
    with app.app_context():
        vm = db.session.get(VMRecord, vm_id)
        vm.expires_at = datetime.now() - timedelta(minutes=10)
        vm.deletion_retry_count = retry_count
        db.session.commit()
    return vm_id, box_id


@patch("app.proxmox_service.ProxmoxAPI")
def test_expiry_delete_waits_for_task_success(mock_api, app):
    """A failed qmdestroy task must not count as a deleted VM."""
    with app.app_context():
        vm = VMRecord(
            vmid=100,
            vm_name="expired",
            vm_type="qemu",
            node="pve",
            template_name="homework/vm",
            student_name="student",
            expires_at=datetime.now() - timedelta(minutes=1),
        )
    # Listed under the record's own name: the destroy verifies identity
    # before it mutates anything.
    proxmox, endpoints = _proxmox_with_qemu_endpoints(
        mock_api, [100], names={100: "expired"})
    endpoints[100].delete.return_value = "delete-100"
    _set_task_results(proxmox, {
        "delete-100": {
            "status": "stopped", "exitstatus": "locked",
        },
    })

    with pytest.raises(BackendError):
        ProxmoxBackend(client=proxmox).destroy(
            VMRef.from_record(vm), DestroyPolicy.STRICT)
    endpoints[100].delete.assert_called_once_with()


@patch("app.proxmox_service.ProxmoxAPI")
def test_expiry_keeps_retrying_and_alerts_only_once(mock_api, app):
    """Five failures alert once without dropping the only tracking row."""
    from app.models import AlertOutbox
    vm_id, _ = _expired_vm(app, retry_count=4)
    _, endpoints = _proxmox_with_qemu_endpoints(mock_api, [100])
    endpoints[100].status.stop.post.side_effect = Exception("cluster locked")

    _run_one_expiry_cycle(app)

    with app.app_context():
        vm = db.session.get(VMRecord, vm_id)
        assert vm is not None, "max retries must never delete a live VMRecord"
        assert vm.deletion_retry_count == 5
        assert vm.deletion_alert_sent is True
        vm.deletion_last_attempt_at = datetime.now() - timedelta(hours=2)
        db.session.commit()

    _run_one_expiry_cycle(app)

    with app.app_context():
        vm = db.session.get(VMRecord, vm_id)
        assert vm is not None
        assert vm.deletion_retry_count == 6
        assert AlertOutbox.query.filter_by(
            alert_type="vm_deletion_failed").count() == 1


@patch("app.proxmox_service.ProxmoxAPI")
def test_expiry_backoff_skips_recent_failed_vm(mock_api, app):
    """A recently failed VM is not hammered again on the next minute tick."""
    vm_id, _ = _expired_vm(app, retry_count=2)
    _, endpoints = _proxmox_with_qemu_endpoints(mock_api, [100])
    with app.app_context():
        vm = db.session.get(VMRecord, vm_id)
        vm.deletion_last_attempt_at = datetime.now()
        db.session.commit()

    _run_one_expiry_cycle(app)

    endpoints[100].status.stop.post.assert_not_called()
    with app.app_context():
        assert db.session.get(VMRecord, vm_id).deletion_retry_count == 2


@pytest.mark.parametrize("status,duration,extend", [
    ("active", 480, 0),
    ("active", 240, 360),  # Ten minutes over, inside the grace.
    ("active", None, 0),
    ("deploying", 480, 0),
])
@patch("app.proxmox_service.ProxmoxAPI")
def test_expiry_preserves_arena_past_its_catalog_uptime(
        mock_api, app, client, status, duration, extend):
    vm_id, _ = _expired_vm(app, koth=True)
    _login_admin(client)
    started_at = datetime.now() - timedelta(minutes=250)
    with app.app_context():
        game = db.session.get(KothGame, db.session.get(VMRecord, vm_id).koth_game_id)
        game_id = game.id
        game.status = status
        game.is_active = status == "active"
        game.started_at = started_at if status == "active" else None
        game.duration_minutes = duration
        if status == "active" and duration is not None:
            game.ends_at = started_at + timedelta(minutes=duration)
        db.session.commit()

    if extend:
        assert client.patch(f"/koth/api/games/{game_id}", json={
            "extend_minutes": extend,
        }).status_code == 200

    proxmox, endpoints = _proxmox_with_qemu_endpoints(mock_api, [100])
    endpoints[100].delete.return_value = "delete-100"
    _set_task_results(proxmox, {})
    from app.routes.koth_admin import _acquire_game_lock

    lock = _acquire_game_lock(game_id) if status == "deploying" else None
    try:
        _run_one_expiry_cycle(app)
        with app.app_context():
            assert not db.session.get(VMRecord, vm_id).destroyed
        endpoints[100].delete.assert_not_called()
        for path in ("/api/vms", "/admin/vms"):
            assert client.get(path).json["vms"][0]["game_managed_expiry"] is True
        with patch("app.routes.vm_listing.backend_for", side_effect=RuntimeError("offline")):
            detail = client.get("/api/vms/100").json
            listing = client.get("/list").json
        assert detail["vm"]["game_managed_expiry"] is True, detail
        assert listing["students"][0]["deployment_groups"][0]["game_managed_expiry"] is True
    finally:
        if lock is not None:
            lock.release()


# Catches an extension accepted while the expiry pass, which decided on the
# old end time, is destroying the game's machines.
@patch("app.proxmox_service.ProxmoxAPI")
def test_a_game_cannot_be_extended_once_its_machines_may_be_expiring(
        mock_api, app, client):
    vm_id, _ = _expired_vm(app, koth=True)
    _login_admin(client)
    with app.app_context():
        game = db.session.get(KothGame, db.session.get(VMRecord, vm_id).koth_game_id)
        game_id = game.id
        game.status, game.is_active = "active", True
        game.started_at = datetime.now() - timedelta(minutes=80)
        game.duration_minutes = 60
        game.ends_at = ended = game.started_at + timedelta(minutes=60)
        db.session.commit()
    proxmox, endpoints = _proxmox_with_qemu_endpoints(mock_api, [100])
    _set_task_results(proxmox, {})
    answers = []

    def edit_during_delete():
        answers.extend(
            client.patch(f"/koth/api/games/{game_id}", json=change).status_code
            for change in ({"extend_minutes": 60}, {"duration_minutes": None}))
        return "delete-100"
    endpoints[100].delete.side_effect = edit_during_delete
    with patch("app.tasks._resume_koth_scorer"):
        _run_one_expiry_cycle(app)

    assert answers == [409, 409]
    with app.app_context():
        game = db.session.get(KothGame, game_id)
        assert (game.duration_minutes, game.ends_at) == (60, ended)
        assert db.session.get(VMRecord, vm_id).destroyed
    # Other settings of the game stay editable.
    assert client.patch(f"/koth/api/games/{game_id}",
                        json={"claim_cooldown_sec": 5}).status_code == 200


@pytest.mark.parametrize("status,late_minutes,destroyed", [
    ("deploying", None, True),
    ("active", 14, False),
    ("active", 16, True),
])
@patch("app.proxmox_service.ProxmoxAPI")
def test_expiry_falls_back_if_game_abandoned_or_past_grace(
        mock_api, app, status, late_minutes, destroyed):
    vm_id, _ = _expired_vm(app, koth=True)
    with app.app_context():
        game = db.session.get(KothGame, db.session.get(VMRecord, vm_id).koth_game_id)
        game.status = status
        game.is_active = status == "active"
        if late_minutes is not None:
            game.ends_at = datetime.now() - timedelta(minutes=late_minutes)
        db.session.commit()
    proxmox, endpoints = _proxmox_with_qemu_endpoints(mock_api, [100])
    endpoints[100].delete.return_value = "delete-100"
    _set_task_results(proxmox, {})
    # An outage in the scorer recovery must not affect expiry.
    with patch("apscheduler.schedulers.background.BackgroundScheduler.start",
               side_effect=RuntimeError("cannot start scorer")):
        _run_one_expiry_cycle(app)

    with app.app_context():
        assert db.session.get(VMRecord, vm_id).destroyed is destroyed


@pytest.mark.parametrize("stopped_scheduler", [False, True])
@patch("app.proxmox_service.ProxmoxAPI")
def test_expiry_restarts_dead_scorer_for_unlimited_game(mock_api, app, stopped_scheduler):
    from app import koth_scorer
    _, box_id = _expired_vm(app, koth=True)
    with app.app_context():
        box = db.session.get(KothBox, box_id)
        box.ips = ["192.0.2.1"]
        game = db.session.get(KothGame, box.game_id)
        game_id = game.id
        game.status = "active"
        game.is_active = True
        game.scan_interval_sec = 90
        db.session.commit()
    _proxmox_with_qemu_endpoints(mock_api, [100])
    if stopped_scheduler:
        koth_scorer.start_scheduler(app)
        koth_scorer._scheduler.shutdown()
    try:
        _run_one_expiry_cycle(app)
        scheduler = koth_scorer._scheduler
        assert scheduler is not None, "expiry did not restore scoring"
        scheduler.get_job("koth_tick").func()
        with app.app_context():
            assert db.session.get(KothGame, game_id).scoring_iteration == 1
    finally:
        koth_scorer.stop_scheduler()


@patch("app.proxmox_service.ProxmoxAPI")
def test_expiry_rechecks_arena_under_lifecycle_lock(mock_api, app):
    vm_id, _ = _expired_vm(app, koth=True)
    proxmox, endpoints = _proxmox_with_qemu_endpoints(mock_api, [100])
    endpoints[100].delete.return_value = "delete-100"
    _set_task_results(proxmox, {})
    real_lock = vm_tasks.vm_lifecycle_lock

    @contextmanager
    def activate_before_lock(vmid):
        with app.app_context():
            game = db.session.get(KothGame, db.session.get(VMRecord, vm_id).koth_game_id)
            game.status = "active"
            game.is_active = True
            db.session.commit()
        with real_lock(vmid):
            yield

    with patch.object(vm_tasks, "vm_lifecycle_lock", activate_before_lock):
        _run_one_expiry_cycle(app)

    endpoints[100].delete.assert_not_called()


@patch("app.proxmox_service.ProxmoxAPI")
def test_expiry_removes_failed_deploy_leftover_during_active_game(mock_api, app):
    vm_id, _ = _expired_vm(app, koth=True)
    with app.app_context():
        vm = db.session.get(VMRecord, vm_id)
        vm.template_name = "failed-deploy-leftover/arena/box"
        vm.deployment_id = LAUNCH
        game = db.session.get(KothGame, vm.koth_game_id)
        game.status = "active"
        game.is_active = True
        db.session.commit()
    proxmox, endpoints = _proxmox_with_qemu_endpoints(mock_api, [100])
    endpoints[100].delete.return_value = "delete-100"
    _set_task_results(proxmox, {})

    _run_one_expiry_cycle(app)

    with app.app_context():
        assert db.session.get(VMRecord, vm_id).destroyed


@patch("app.proxmox_service.ProxmoxAPI")
def test_expiry_keeps_processing_when_next_candidate_is_deleted(mock_api, app):
    with app.app_context():
        for vmid in (100, 101, 102):
            db.session.add(VMRecord(
                vmid=vmid, vm_name=f"vm-{vmid}", vm_type="qemu", node="pve",
                template_name="homework/vm", student_name="student",
                expires_at=datetime.now() - timedelta(minutes=1),
            ))
        db.session.commit()
    proxmox, endpoints = _proxmox_with_qemu_endpoints(mock_api, [100, 101, 102])
    for vmid, endpoint in endpoints.items():
        endpoint.delete.return_value = f"delete-{vmid}"
    _set_task_results(proxmox, {})

    def retire_next(**_kwargs):
        with app.app_context():
            db.session.delete(VMRecord.query.filter_by(vmid=101).one())
            db.session.commit()
        return "delete-100"

    endpoints[100].delete.side_effect = retire_next
    _run_one_expiry_cycle(app)

    with app.app_context():
        assert VMRecord.query.count() == 0
    endpoints[101].delete.assert_not_called()


@patch("app.proxmox_service.ProxmoxAPI")
def test_failed_redeploy_vm_remains_eligible_for_expiry(mock_api, app, client):
    from app.routes import koth_admin

    old_id, _ = _admin_with_vm(app, koth=True)
    _login_admin(client)
    with app.app_context():
        old = db.session.get(VMRecord, old_id)
        game = db.session.get(KothGame, old.koth_game_id)
        game_id = game.id
        game.status = "active"
        game.is_active = True
        old.destroyed = True
        db.session.commit()
    new_name = f"koth-{game_id}-new"
    proxmox, endpoints = _proxmox_with_qemu_endpoints(mock_api, [101], names={101: new_name})
    new_inventory = proxmox.cluster.resources.get.return_value
    proxmox.cluster.resources.get.return_value = []
    endpoints[101].delete.side_effect = RuntimeError("guest locked")
    _set_task_results(proxmox, {})

    def clone(**_kwargs):
        proxmox.cluster.resources.get.return_value = new_inventory
        vm = VMRecord(vmid=101, vm_name=new_name, vm_type="qemu", node="pve",
                      template_name="arena/new", student_name=str(game_id),
                      deployment_id=LAUNCH,
                      koth_game_id=game_id,
                      expires_at=datetime.now() + timedelta(hours=4))
        db.session.add(vm)
        db.session.commit()
        return [vm]

    with patch.object(koth_admin, "_resolve_koth_group",
                      return_value=({"templates": [{"name": "new"}]}, None)), \
            patch.object(koth_admin, "deploy_bundle", side_effect=clone), \
            patch.object(koth_admin, "_materialize_koth_boxes",
                         side_effect=RuntimeError("cannot save box")):
        response = client.post(f"/koth/api/games/{game_id}/redeploy")
    assert response.status_code == 500
    endpoints[101].delete.side_effect = None
    endpoints[101].delete.return_value = "delete-101"

    _run_one_expiry_cycle(app)

    with app.app_context():
        assert db.session.get(KothGame, game_id).status == "active"
        assert VMRecord.query.filter_by(vmid=101).one().destroyed


def test_auto_end_rechecks_deadline_after_a_racing_extension(app):
    from app import koth_scorer
    from app.routes import koth_admin

    with app.app_context():
        game = KothGame(name="Arena", deployment_group_name="arena",
                        entry_vlan_tag=300, internal_vlan_tag=400, status="active",
                        is_active=True, ends_at=datetime.now() - timedelta(seconds=1))
        db.session.add(game)
        db.session.commit()
        game_id = game.id

    acquire = koth_admin._acquire_game_lock

    def extend_before_lock(game_id):
        with app.app_context():
            db.session.get(KothGame, game_id).ends_at = datetime.now() + timedelta(minutes=30)
            db.session.commit()
        return acquire(game_id)

    with patch.object(koth_admin, "_acquire_game_lock", extend_before_lock), \
            patch.object(koth_admin, "_destroy_game_vms") as teardown, app.app_context():
        koth_scorer.run_tick(game_id)
        assert db.session.get(KothGame, game_id).status == "active"
    teardown.assert_not_called()


@patch("app.proxmox_service.ProxmoxAPI")
def test_auto_end_destroys_arena_even_before_catalog_expiry(mock_api, app):
    from app import koth_scorer

    vm_id, _ = _admin_with_vm(app, koth=True)
    proxmox, endpoints = _proxmox_with_qemu_endpoints(mock_api, [100])
    endpoints[100].delete.return_value = "delete-100"
    _set_task_results(proxmox, {})
    with app.app_context():
        vm = db.session.get(VMRecord, vm_id)
        game = db.session.get(KothGame, vm.koth_game_id)
        game.status = "active"
        game.is_active = True
        game.ends_at = datetime.now() - timedelta(seconds=1)
        db.session.commit()

        koth_scorer.run_tick(game.id)

        assert game.status == "ended"
        assert vm.destroyed


@patch("app.proxmox_service.ProxmoxAPI")
def test_expiry_marks_koth_record_destroyed_instead_of_deleting(mock_api, app):
    """Expiry preserves KothBox history after a confirmed successful delete."""
    vm_id, box_id = _expired_vm(app, koth=True)
    with app.app_context():
        game = db.session.get(KothGame, db.session.get(VMRecord, vm_id).koth_game_id)
        game.status = "ended"
        db.session.commit()
    proxmox, endpoints = _proxmox_with_qemu_endpoints(mock_api, [100])
    endpoints[100].delete.return_value = "delete-100"
    _set_task_results(proxmox, {
        "delete-100": {"status": "stopped", "exitstatus": "OK"},
    })

    _run_one_expiry_cycle(app)

    with app.app_context():
        vm = db.session.get(VMRecord, vm_id)
        box = db.session.get(KothBox, box_id)
        assert vm is not None and vm.destroyed is True
        assert vm.destroyed_at is not None
        assert box.vm_record_id == vm_id


@patch("app.proxmox_service.ProxmoxAPI")
@patch("app.proxmox_service.wait_for_proxmox_task")
def test_cleanup_keeps_cluster_listed_vm_after_ambiguous_missing_errors(
        mock_wait, mock_api):
    proxmox, endpoints = _proxmox_with_qemu_endpoints(
        mock_api, [100], names={100: "student-vm"})
    ambiguous = ResourceException(
        500, "Internal Server Error",
        "configuration file nodes/pve/qemu-server/100.conf does not exist")
    endpoints[100].status.stop.post.side_effect = ambiguous
    endpoints[100].delete.side_effect = ambiguous
    proxmox.cluster.resources.get.return_value = [
        {"vmid": 100, "name": "student-vm", "node": "pve", "type": "qemu"},
    ]
    reset_cluster_vm_index()

    destroyed = cleanup_vms([
        {"vmid": 100, "node": "pve", "vm_type": "qemu",
         "vm_name": "student-vm", "deployment_id": LAUNCH},
    ])

    assert destroyed == set()
    endpoints[100].delete.assert_called_once()


@patch("app.proxmox_service.ProxmoxAPI")
def test_cleanup_retires_only_when_fresh_inventory_confirms_absence(mock_api):
    proxmox, endpoints = _proxmox_with_qemu_endpoints(mock_api, [100])
    endpoints[100].status.stop.post.side_effect = ResourceException(
        404, "Not Found", "VM 100 does not exist")
    proxmox.cluster.resources.get.return_value = []
    proxmox.access.permissions.get.side_effect = lambda path: {path: {'VM.Audit': 1}}
    reset_cluster_vm_index()

    destroyed = cleanup_vms([
        {"vmid": 100, "node": "pve", "vm_type": "qemu",
         "vm_name": "student-vm", "deployment_id": LAUNCH},
    ])

    assert destroyed == {100}
    endpoints[100].delete.assert_not_called()


@patch("app.proxmox_service.ProxmoxAPI")
def test_cleanup_keeps_vm_when_absence_inventory_read_fails(mock_api):
    proxmox, endpoints = _proxmox_with_qemu_endpoints(mock_api, [100])
    ambiguous = ResourceException(404, "Not Found", "VM 100 does not exist")
    endpoints[100].status.stop.post.side_effect = ambiguous
    endpoints[100].delete.side_effect = ambiguous
    proxmox.cluster.resources.get.side_effect = RuntimeError("inventory down")
    reset_cluster_vm_index()

    destroyed = cleanup_vms([
        {"vmid": 100, "node": "pve", "vm_type": "qemu",
         "vm_name": "student-vm", "deployment_id": LAUNCH},
    ])

    assert destroyed == set()


@patch("app.proxmox_service.ProxmoxAPI")
def test_expiry_keeps_cluster_listed_vm_after_ambiguous_missing_error(
        mock_api, app):
    vm_id, _ = _expired_vm(app)
    proxmox, endpoints = _proxmox_with_qemu_endpoints(mock_api, [100])
    endpoints[100].delete.side_effect = ResourceException(
        500, "Internal Server Error",
        "configuration file nodes/pve/qemu-server/100.conf does not exist")
    proxmox.cluster.resources.get.return_value = [
        {"vmid": 100, "name": "vm-100", "node": "pve", "type": "qemu"},
    ]
    _set_task_results(proxmox, {
        "stop-100": {"status": "stopped", "exitstatus": "OK"},
    })
    reset_cluster_vm_index()

    _run_one_expiry_cycle(app)

    with app.app_context():
        assert db.session.get(VMRecord, vm_id) is not None


@patch("app.proxmox_service.ProxmoxAPI")
def test_bulk_destroy_keeps_cluster_listed_vm_after_ambiguous_missing_error(
        mock_api, app, client):
    vm_id, _ = _admin_with_vm(app)
    _login_admin(client)
    proxmox, endpoints = _proxmox_with_qemu_endpoints(mock_api, [100])
    endpoints[100].delete.side_effect = ResourceException(
        500, "Internal Server Error",
        "configuration file nodes/pve/qemu-server/100.conf does not exist")
    proxmox.cluster.resources.get.return_value = [
        {"vmid": 100, "name": "vm-100", "node": "pve", "type": "qemu"},
    ]
    _set_task_results(proxmox, {
        "stop-100": {"status": "stopped", "exitstatus": "OK"},
    })
    reset_cluster_vm_index()

    response = client.post("/admin/bulk-destroy", json={"vm_ids": [vm_id]})

    assert response.get_json()["destroyed"] == 0
    with app.app_context():
        assert db.session.get(VMRecord, vm_id) is not None


@patch("app.proxmox_service.ProxmoxAPI")
def test_destroy_keeps_record_when_absence_inventory_read_fails(
        mock_api, app, client):
    vm_id = _student_with_vm(app)
    _login_student(client)
    proxmox, endpoints = _proxmox_with_qemu_endpoints(mock_api, [100])
    endpoints[100].config.get.side_effect = ResourceException(
        500, "Internal Server Error", "configuration file does not exist")
    endpoints[100].delete.side_effect = ResourceException(
        404, "Not Found", "VM 100 does not exist")
    proxmox.cluster.resources.get.side_effect = RuntimeError("inventory down")
    reset_cluster_vm_index()

    response = client.post("/destroy", data={"deployment_group": "homework"})

    assert response.get_json()["success"] is False
    with app.app_context():
        assert db.session.get(VMRecord, vm_id) is not None


@patch("app.proxmox_service.ProxmoxAPI")
def test_destroy_waiting_on_lifecycle_lock_never_touches_replacement(
        mock_api, app):
    old_id = _student_with_vm(app)
    proxmox, endpoints = _proxmox_with_qemu_endpoints(mock_api, [100])
    proxmox.cluster.resources.get.return_value = [
        {"vmid": 100, "name": "replacement", "node": "pve", "type": "qemu"},
    ]
    reset_cluster_vm_index()
    waiting = threading.Event()
    finished = threading.Event()
    response_data = {}
    real_lock = proxmox_service.vm_lifecycle_lock

    @contextmanager
    def observed_lock(vmid):
        waiting.set()
        with real_lock(vmid):
            yield

    def request_destroy():
        with app.test_client() as thread_client:
            _login_student(thread_client)
            with patch("app.routes.vm_lifecycle.vm_lifecycle_lock",
                       side_effect=observed_lock):
                response = thread_client.post(
                    "/destroy", data={"deployment_group": "homework"})
                response_data.update(response.get_json())
        finished.set()

    with real_lock(100):
        request_thread = threading.Thread(target=request_destroy)
        request_thread.start()
        assert waiting.wait(timeout=5), "destroy request never reached lifecycle lock"
        with app.app_context():
            old = db.session.get(VMRecord, old_id)
            db.session.delete(old)
            db.session.commit()
            replacement = VMRecord(
                vmid=100,
                vm_name="replacement",
                vm_type="qemu",
                node="pve",
                template_name="replacement/vm",
                student_name="other",
                expires_at=datetime.now() + timedelta(hours=1),
            )
            db.session.add(replacement)
            db.session.commit()

    assert finished.wait(timeout=5), "destroy request did not finish"
    request_thread.join()
    endpoints[100].status.stop.post.assert_not_called()
    endpoints[100].delete.assert_not_called()
    with app.app_context():
        replacement = VMRecord.query.filter_by(vmid=100).one()
        assert replacement.vm_name == "replacement"


@patch("app.proxmox_service.ProxmoxAPI")
@patch("app.proxmox_service.wait_for_proxmox_task",
       return_value={"success": True, "status": "stopped"})
def test_cleanup_refuses_untracked_guest_without_expected_name(
        _mock_wait, mock_api):
    _, endpoints = _proxmox_with_qemu_endpoints(mock_api, [100])

    destroyed = cleanup_vms([
        {"vmid": 100, "node": "pve", "vm_type": "qemu"},
    ])

    assert destroyed == set()
    endpoints[100].status.stop.post.assert_not_called()
    endpoints[100].delete.assert_not_called()


@patch("app.proxmox_service.ProxmoxAPI")
def test_destroy_refreshes_transaction_and_commits_while_lock_is_held(
        mock_api, app, client):
    _student_with_vm(app)
    _login_student(client)
    proxmox, endpoints = _proxmox_with_qemu_endpoints(
        mock_api, [100], names={100: "student-student-vm-100"})
    endpoints[100].delete.return_value = "delete-100"
    _set_task_results(proxmox, {
        "stop-100": {"status": "stopped", "exitstatus": "OK"},
        "delete-100": {"status": "stopped", "exitstatus": "OK"},
    })
    lock_held = False
    commit_states = []
    real_commit = db.session.commit
    real_lock = proxmox_service.vm_lifecycle_lock

    @contextmanager
    def observed_lock(vmid):
        nonlocal lock_held
        with real_lock(vmid):
            lock_held = True
            try:
                yield
            finally:
                lock_held = False

    def observed_commit():
        commit_states.append(lock_held)
        return real_commit()

    with patch("app.routes.vm_lifecycle.vm_lifecycle_lock",
               side_effect=observed_lock), patch.object(
                   db.session, "commit", side_effect=observed_commit
               ), patch.object(
                   db.session, "rollback", wraps=db.session.rollback
               ) as rollback:
        response = client.post(
            "/destroy", data={"deployment_group": "homework"})

    assert response.get_json()["success"] is True
    assert rollback.call_count >= 1
    assert True in commit_states
