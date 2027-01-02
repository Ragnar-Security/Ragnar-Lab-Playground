"""The portal with the catalog, the people and the pretend servers of the preview,
for tests that compare what it answers with tests/fixtures/lab_api.

    from tests.lab_portal import portal  # noqa: F401  (a fixture)
"""

import copy
import importlib
import json
import sqlite3
from datetime import datetime, timedelta
from pathlib import Path

import pytest

from app import lab_jobs, lab_view, proxmox_service, template_manager
from app.backends import register_backend_factory
from app.lab_jobs import DESTROY, LAUNCH, Ended, LaunchPlan, NewJob
from app.models import (
    KothGame, LabJob, LaunchClaim, StudentGroup, User, VMRecord, db, launch_key)
from app.routes import utils
from app.template_manager import get_deployment_group_by_name, load_template_config
from tests.lab_api import cases
from tests.preview.proxmox import PretendProxmox
from tests.preview.scenarios import seed

CATALOG = Path(__file__).resolve().parent / 'preview' / 'catalog.yaml'
LONG_LOGIN = cases('labs')['all_legacy']['lab']['staff']['owner']


class Portal:
    def __init__(self, app, proxmox):
        self.app, self.proxmox = app, proxmox
        self.jobs = app.extensions['lab_jobs']
        self.clouds = {name: seed.PreviewBackend(name) for name in ('aws', 'gcp')}
        for name, backend in self.clouds.items():
            register_backend_factory(name, lambda backend=backend: backend)
        with app.app_context():
            for login in ('staff', 'staff02', 'student', LONG_LOGIN):
                db.session.add(User(login_id=login, is_admin=login.startswith('staff'),
                                    session_version=1, password_hash='none'))
            db.session.flush()
            seed._add_people()
            db.session.commit()

    def client(self, login):
        with self.app.app_context():
            user = User.query.filter_by(login_id=login).one()
            values = {'user_id': user.id, 'session_version': user.session_version}
        client = self.app.test_client()
        with client.session_transaction() as session:
            session.update(values)
        return client

    def get(self, login, path):
        return self.client(login).get(path).get_json()

    def user_id(self, login):
        return User.query.filter_by(login_id=login).one().id

    def seed_all(self):
        """Everything the preview shows to staff."""
        self.app.extensions['preview_proxmox'] = self.proxmox
        with self.app.app_context():
            for model in (StudentGroup, User):
                for row in model.query.filter(
                        model.login_id.like('student0%') if model is User else True):
                    db.session.delete(row)
            db.session.commit()
            seed.register(self.app)

    def add_lab(self, lab, *, backend=None, owner='student', first_id=1, **record_values):
        """The machines of one example of a lab, also of one that does not say
        whose it is or where it runs."""
        lab = copy.deepcopy(lab)
        lab.setdefault('staff', {'owner': owner})
        lab['runs_on'] = lab['runs_on'] or {'kind': backend or 'proxmox'}
        for number, host in enumerate(lab['hosts'], start=first_id):
            host.setdefault('staff', {'record_id': number, 'vmid': 9000 + number,
                                      'node': 'node1', 'tier': None})
            if host['masked']:
                host['address'] = host['address'].replace('xxx', '77')
        with self.app.app_context():
            people = {user.login_id: user for user in User.query}
            groups = {group.name: group for group in StudentGroup.query}
            seed._add_lab(lab, load_template_config(), people, groups, KothGame.query.first(),
                          self.proxmox, self.clouds)
            db.session.flush()
            numbers = [host['staff']['record_id'] for host in lab['hosts']]
            for record in VMRecord.query.filter(VMRecord.id.in_(numbers)):
                for name, value in record_values.items():
                    setattr(record, name, value)
            db.session.commit()
        return numbers

    def launch(self, lab, work, *, starter='student', group=None, choice=None, staff_only=False,
               release=(), request_key=None):
        """Launch `lab` as a job whose thread does `work`. Returns the job's id."""
        with self.app.app_context():
            config = load_template_config()
            catalog_group = get_deployment_group_by_name(config, lab)
            order = catalog_group.get('deploy_order')
            places = ([tier['backend'] for tier in order] if order
                      else [catalog_group.get('backend', 'proxmox')])
            plan = LaunchPlan(catalog_group['templates'], places, has_order=bool(order))
            owner = StudentGroup.query.filter_by(name=group).one() if group else None
            return self.jobs.start(NewJob(
                kind=LAUNCH, lab_name=lab, user_id=self.user_id(starter),
                owner_name=group or starter, owner_group_id=owner.id if owner else None,
                machines=plan.machines(None if order else places[0]), steps=plan.steps(places[0]),
                plan=plan, backend=None if order else places[0], choice=choice,
                staff_only=staff_only, request_key=request_key), work, release=release)

    def destroy(self, numbers, work, *, starter='student', launch=None, is_bulk=False):
        """Destroy the records with these numbers as a job."""
        with self.app.app_context():
            records = [db.session.get(VMRecord, number) for number in numbers]
            machines, steps = lab_view.plan_destroy(records, is_bulk=is_bulk)
            first = records[0]
            return self.jobs.start(NewJob(
                kind=DESTROY, lab_user_id=first.created_by_user_id, lab_name=(f'{len(records)} machines' if is_bulk
                                        else lab_view.lab_and_host(first)[0]),
                user_id=self.user_id(starter), owner_name='' if is_bulk else first.student_name,
                owner_group_id=None if is_bulk else first.owner_group_id, machines=machines,
                steps=steps, staff_only=is_bulk or first.staff_managed,
                launch_key=None if is_bulk else launch or launch_key(first),
                backend=None if is_bulk else first.backend, policy='best_effort'), work)

    def claim(self, deployment_id, *vmids, lab='Pivot Lab', backend='proxmox', owner='student'):
        with self.app.app_context():
            for vmid in vmids:
                db.session.add(LaunchClaim(
                    vmid=vmid, backend=backend, deployment_id=deployment_id,
                    request_id=f'{deployment_id}-{vmid}', student_name=owner,
                    template_name=f'failed-deploy-leftover/{lab}/machine',
                    entry=json.dumps({
                        'vmid': vmid, 'vm_name': f'student-{owner}-machine', 'vm_type': 'qemu',
                        'node': 'node1', 'backend': backend, 'deployment_id': deployment_id,
                        'student_name': owner,
                        'template_name': f'failed-deploy-leftover/{lab}/machine'}),
                    sent_at=datetime.now().timestamp()))
            db.session.commit()

    def settle_claims(self, deployment_id):
        with self.app.app_context():
            LaunchClaim.query.filter_by(deployment_id=deployment_id).delete()
            db.session.commit()

    def remove(self, *numbers):
        """The records go, as when their machines are deleted."""
        with self.app.app_context():
            VMRecord.query.filter(VMRecord.id.in_(numbers)).delete()
            db.session.commit()

    def run(self, function):
        with self.app.app_context():
            return function()

    def write(self):
        """What the writer does all the time: no thread does it in a test."""
        self.run(self.jobs.write_changes)

    def job(self, job_id, *, write=True):
        """The stored row, with its steps."""
        if write:
            self.write()
        with self.app.app_context():
            job = db.session.get(LabJob, job_id)
            if job is not None:
                list(job.steps)
                db.session.expunge_all()
            return job

    def seen(self, login, job_id, *, scope='mine', write=True):
        """The job as this person reads it, None if it is not in the list."""
        if write:
            self.write()
        answer = self.get(login, f'/api/jobs?scope={scope}')
        return next((job for job in answer['jobs'] if job['id'] == job_id), None)

    def lose_answers(self, monkeypatch, number=1):
        """The next commits are stored, but their answers never arrive."""
        with self.app.app_context():
            dialect = db.engine.dialect
        commit, lost = dialect.do_commit, []

        def lose(connection):
            commit(connection)
            if len(lost) < number:
                lost.append(1)
                raise sqlite3.OperationalError('the server has gone away')
        monkeypatch.setattr(dialect, 'do_commit', lose)

    def restart(self, monkeypatch):
        """Another process starts, which knows nothing of the jobs of this one."""
        monkeypatch.setattr(lab_jobs, 'RUNNER', f'{lab_jobs.RUNNER[:-1]}x')
        spawn = self.app.extensions['lab_job_spawn']
        lab_jobs.init_app(self.app, testing=False)
        self.app.extensions['lab_job_spawn'] = spawn
        self.jobs = self.app.extensions['lab_jobs']


def recorded(progress):
    """What the launch path does in the transaction that commits the records."""
    progress.stage_recorded(db.session)
    db.session.commit()
    return Ended('done')


@pytest.fixture
def portal(app, monkeypatch):
    config = importlib.import_module('app.config')
    monkeypatch.setattr(template_manager, 'TEMPLATES_FILE', str(CATALOG))
    monkeypatch.setattr(config, 'ENABLED_BACKENDS', ('proxmox', 'aws', 'gcp'))
    monkeypatch.setattr(config, 'AWS_REGION', 'us-east-1')
    monkeypatch.setattr(config, 'GCP_REGION', 'us-east1')
    monkeypatch.setattr(config, 'GCP_ROUTER_INSTANCE', 'router')
    monkeypatch.setattr(config, 'AWS_ROUTER_INSTANCE_ID', '')
    monkeypatch.setattr(config, 'VPN_MODE', 'headscale')
    monkeypatch.setitem(app.config, 'VPN_MODE', 'headscale')
    proxmox = PretendProxmox()
    monkeypatch.setattr(proxmox_service, 'ProxmoxAPI', lambda *args, **kwargs: proxmox)
    proxmox_service.reset_cluster_vm_index()
    lab_view._last_addresses.clear()
    with utils._IP_CACHE_LOCK:
        utils._IP_CACHE.clear()
    yield Portal(app, proxmox)
    proxmox_service.reset_cluster_vm_index()


def soon(**delta):
    return datetime.now() + timedelta(**delta)
