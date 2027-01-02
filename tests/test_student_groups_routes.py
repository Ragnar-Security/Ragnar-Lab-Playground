"""Tests for /admin/groups routes."""

import io
import json
import unittest
from app import create_app
from app.models import db, KothGame, User, StudentGroup, StudentGroupMember, StudentWhitelist
from tests.backends.fake_backend import StaticInventoryBackend
from tests.test_network_protection import record_verified_protection


def _mk_user(login_id, password='pw', is_admin=False):
    u = User(login_id=login_id, full_name=login_id.title(), is_admin=is_admin)
    u.set_password(password)
    return u


class GroupsRoutesBaseTestCase(unittest.TestCase):
    def setUp(self):
        self.app = create_app(testing=True)
        self.app.config['TESTING'] = True
        self.app.config['SQLALCHEMY_DATABASE_URI'] = 'sqlite:///:memory:'
        self.app.config['SQLALCHEMY_TRACK_MODIFICATIONS'] = False
        self.app.config['SECRET_KEY'] = 'test'
        self.client = self.app.test_client()
        self.ctx = self.app.app_context()
        self.ctx.push()
        db.create_all()
        self.admin = _mk_user('adminuser', 'pw', is_admin=True)
        self.student = _mk_user('studentuser', 'pw')
        db.session.add_all([self.admin, self.student])
        db.session.commit()

    def tearDown(self):
        db.session.remove()
        db.drop_all()
        self.ctx.pop()

    def login(self, login_id, password='pw'):
        return self.client.post('/auth/login', data={
            'login_id': login_id, 'password': password,
        })


class ListAndCreateTestCase(GroupsRoutesBaseTestCase):
    def test_non_admin_forbidden(self):
        self.login('studentuser')
        r = self.client.get('/admin/groups')
        self.assertIn(r.status_code, (401, 403))

    def test_list_empty(self):
        self.login('adminuser')
        r = self.client.get('/admin/groups')
        self.assertEqual(r.status_code, 200)
        self.assertEqual(json.loads(r.data), {'groups': []})

    def test_create_auto_allocates_vlan(self):
        self.login('adminuser')
        r = self.client.post('/admin/groups',
                             json={'name': 'team-alpha', 'display_name': 'Team Alpha'})
        self.assertEqual(r.status_code, 201, r.data)
        body = json.loads(r.data)
        self.assertEqual(body['group']['name'], 'team-alpha')
        self.assertEqual(body['group']['entry_vlan_tag'], 300)
        self.assertEqual(body['group']['internal_vlan_tag'], 400)

    def test_create_accepts_explicit_vlan(self):
        self.login('adminuser')
        r = self.client.post('/admin/groups', json={
            'name': 't', 'display_name': 'T',
            'entry_vlan_tag': 350, 'internal_vlan_tag': 450,
        })
        self.assertEqual(r.status_code, 201, r.data)
        body = json.loads(r.data)
        self.assertEqual(body['group']['entry_vlan_tag'], 350)
        self.assertEqual(body['group']['internal_vlan_tag'], 450)

    def test_create_rejects_bad_slug(self):
        self.login('adminuser')
        r = self.client.post('/admin/groups',
                             json={'name': 'Bad Name!', 'display_name': 'X'})
        self.assertEqual(r.status_code, 400)

    def test_create_rejects_duplicate_slug(self):
        db.session.add(StudentGroup(name='dup', display_name='Dup'))
        db.session.commit()
        self.login('adminuser')
        r = self.client.post('/admin/groups',
                             json={'name': 'dup', 'display_name': 'X'})
        self.assertEqual(r.status_code, 409)


class DetailUpdateDeleteTestCase(GroupsRoutesBaseTestCase):
    def _create(self, **overrides):
        payload = {'name': 'team-a', 'display_name': 'Team A'}
        payload.update(overrides)
        self.login('adminuser')
        r = self.client.post('/admin/groups', json=payload)
        self.assertEqual(r.status_code, 201, r.data)
        return json.loads(r.data)['group']

    def test_get_detail(self):
        g = self._create()
        r = self.client.get(f"/admin/groups/{g['id']}")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(json.loads(r.data)['group']['name'], 'team-a')

    def test_update_display_name_and_description(self):
        g = self._create()
        r = self.client.put(f"/admin/groups/{g['id']}", json={
            'display_name': 'New Name', 'description': 'desc',
        })
        self.assertEqual(r.status_code, 200)
        body = json.loads(r.data)['group']
        self.assertEqual(body['display_name'], 'New Name')
        self.assertEqual(body['description'], 'desc')

    def test_update_rejects_slug_change(self):
        g = self._create()
        self.client.put(f"/admin/groups/{g['id']}", json={'name': 'renamed'})
        r2 = self.client.get(f"/admin/groups/{g['id']}")
        self.assertEqual(json.loads(r2.data)['group']['name'], 'team-a')

    def test_update_vlan_when_no_active_vms(self):
        g = self._create()
        r = self.client.put(f"/admin/groups/{g['id']}", json={
            'entry_vlan_tag': 355, 'internal_vlan_tag': 455,
        })
        self.assertEqual(r.status_code, 200, r.data)
        body = json.loads(r.data)['group']
        self.assertEqual((body['entry_vlan_tag'], body['internal_vlan_tag']), (355, 455))

    def test_update_vlan_blocked_with_active_vms(self):
        from app.models import VMRecord
        from datetime import datetime, timedelta
        g = self._create()
        now = datetime.now()
        db.session.add(VMRecord(vmid=500, vm_name='x', vm_type='qemu', node='pve',
                                template_name='t', student_name='team-a',
                                owner_group_id=g['id'],
                                created_at=now, expires_at=now + timedelta(hours=1)))
        db.session.commit()
        r = self.client.put(f"/admin/groups/{g['id']}", json={
            'entry_vlan_tag': 355, 'internal_vlan_tag': 455,
        })
        self.assertEqual(r.status_code, 409)

    def test_delete_with_no_active_vms(self):
        from unittest.mock import patch
        g = self._create()
        # delete_group now always runs the Proxmox name-prefix sweep (so an
        # orphaned VM with no VMRecord still gets caught). Mock it to return
        # nothing so the test doesn't hit a real Proxmox connection.
        with patch('app.routes.student_groups.get_backend',
                   return_value=StaticInventoryBackend([])):
            r = self.client.delete(f"/admin/groups/{g['id']}")
        self.assertEqual(r.status_code, 200)
        self.assertIsNone(db.session.get(StudentGroup, g['id']))

    def test_delete_group_does_not_sweep_hyphenated_slug_neighbour(self):
        from unittest.mock import patch

        group = self._create(name='team', display_name='Team')
        inventory = [
            {'vmid': 501, 'node': 'node1', 'vm_type': 'qemu',
             'name': 'group-team-windows-workstation'},
            {'vmid': 502, 'node': 'node1', 'vm_type': 'qemu',
             'name': 'group-team-a-windows-workstation'},
        ]
        swept = []
        # Another machine of the same launch did get a record.
        from datetime import datetime
        from app.models import VMRecord
        db.session.add(VMRecord(
            vmid=500, vm_name='gone', vm_type='qemu', node='node1', template_name='Lab/gone',
            student_name='team', owner_group_id=group['id'], deployment_id='a' * 32,
            expires_at=datetime.now(), destroyed=True))
        db.session.commit()

        class Launched(StaticInventoryBackend):
            def launched_for(self, ref):
                return 'a' * 32 if ref.vmid == 501 else None

        def cleanup(payload, **_checks):
            swept.extend(payload)
            return {item['vmid'] for item in payload}

        with patch('app.routes.student_groups.get_backend',
                   return_value=Launched(inventory)), \
             patch('app.routes.vm_creation.get_backend',
                   return_value=Launched(inventory)), \
             patch('app.routes.student_groups.cleanup_vms',
                   side_effect=cleanup):
            response = self.client.delete(
                f"/admin/groups/{group['id']}?confirm_destroy=1")

        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual([vm['vmid'] for vm in swept], [501])

    def test_delete_blocked_without_confirm_when_active_vms(self):
        from unittest.mock import patch
        from app.models import VMRecord
        from datetime import datetime, timedelta
        g = self._create()
        now = datetime.now()
        db.session.add(VMRecord(vmid=500, vm_name='x', vm_type='qemu', node='pve',
                                template_name='t', student_name='team-a',
                                owner_group_id=g['id'],
                                created_at=now, expires_at=now + timedelta(hours=1)))
        db.session.commit()

        # Mock the Proxmox sweep across both DELETE calls below.
        with patch('app.routes.student_groups.get_backend',
                   return_value=StaticInventoryBackend([])):
            r = self.client.delete(f"/admin/groups/{g['id']}")
            self.assertEqual(r.status_code, 409)

            def fake_cleanup(items, **_checks):
                destroyed = set()
                for item in items:
                    vm = VMRecord.query.filter_by(id=item['db_record_id']).first()
                    if vm:
                        vm.destroyed = True
                        vm.destroyed_at = datetime.now()
                    destroyed.add(item['vmid'])
                db.session.commit()
                return destroyed

            with patch('app.routes.student_groups.cleanup_vms', side_effect=fake_cleanup):
                r2 = self.client.delete(f"/admin/groups/{g['id']}?confirm_destroy=1")

        self.assertEqual(r2.status_code, 200)
        self.assertIsNone(db.session.get(StudentGroup, g['id']))
        self.assertTrue(VMRecord.query.filter_by(vmid=500).first().destroyed)


class MembersTestCase(GroupsRoutesBaseTestCase):
    def _create_group(self):
        self.login('adminuser')
        r = self.client.post('/admin/groups',
                             json={'name': 'team-a', 'display_name': 'A'})
        return json.loads(r.data)['group']

    def test_add_member_by_login_id(self):
        g = self._create_group()
        r = self.client.post(f"/admin/groups/{g['id']}/members",
                             json={'login_id': 'studentuser'})
        self.assertEqual(r.status_code, 201)
        body = json.loads(r.data)
        self.assertEqual(body['member']['user_login_id'], 'studentuser')

    def test_add_member_unknown_user(self):
        g = self._create_group()
        r = self.client.post(f"/admin/groups/{g['id']}/members",
                             json={'login_id': 'nobody'})
        self.assertEqual(r.status_code, 404)

    def test_add_member_already_in_other_group(self):
        from app.models import StudentGroup, StudentGroupMember
        g = self._create_group()
        other = StudentGroup(name='other', display_name='Other')
        db.session.add(other)
        db.session.commit()
        db.session.add(StudentGroupMember(group_id=other.id, user_id=self.student.id))
        db.session.commit()
        r = self.client.post(f"/admin/groups/{g['id']}/members",
                             json={'login_id': 'studentuser'})
        self.assertEqual(r.status_code, 409)

    def test_remove_member(self):
        from app.models import StudentGroupMember
        g = self._create_group()
        self.client.post(f"/admin/groups/{g['id']}/members",
                         json={'login_id': 'studentuser'})
        r = self.client.delete(f"/admin/groups/{g['id']}/members/{self.student.id}")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(StudentGroupMember.query.count(), 0)

    def test_remove_member_warns_on_active_vms_without_confirm(self):
        from app.models import VMRecord
        from datetime import datetime, timedelta
        g = self._create_group()
        self.client.post(f"/admin/groups/{g['id']}/members",
                         json={'login_id': 'studentuser'})
        now = datetime.now()
        db.session.add(VMRecord(vmid=600, vm_name='x', vm_type='qemu', node='pve',
                                template_name='t', student_name='team-a',
                                owner_group_id=g['id'],
                                created_at=now, expires_at=now + timedelta(hours=1)))
        db.session.commit()
        r = self.client.delete(f"/admin/groups/{g['id']}/members/{self.student.id}")
        self.assertEqual(r.status_code, 409)
        r2 = self.client.delete(
            f"/admin/groups/{g['id']}/members/{self.student.id}?confirm_revoke=1")
        self.assertEqual(r2.status_code, 200)


class YamlPreviewTestCase(GroupsRoutesBaseTestCase):
    def test_preview_happy_path(self):
        self.login('adminuser')
        yaml_blob = (
            "groups:\n"
            "  - name: team-x\n"
            "    display_name: Team X\n"
            "    members: [studentuser]\n"
        )
        r = self.client.post('/admin/groups/yaml/preview',
                             data={'file': (io.BytesIO(bytes(yaml_blob, 'utf-8')), 'groups.yaml')},
                             content_type='multipart/form-data')
        self.assertEqual(r.status_code, 200, r.data)
        body = json.loads(r.data)
        self.assertIn('plan_token', body)
        self.assertEqual(len(body['diff']['groups_to_add']), 1)
        self.assertEqual(body['diff']['groups_to_add'][0]['name'], 'team-x')
        self.assertEqual(body['errors'], [])

    def test_preview_flags_duplicate_member(self):
        self.login('adminuser')
        yaml_blob = (
            "groups:\n"
            "  - name: a\n"
            "    display_name: A\n"
            "    members: [studentuser]\n"
            "  - name: b\n"
            "    display_name: B\n"
            "    members: [studentuser]\n"
        )
        r = self.client.post('/admin/groups/yaml/preview',
                             data={'file': (io.BytesIO(bytes(yaml_blob, 'utf-8')), 'groups.yaml')},
                             content_type='multipart/form-data')
        self.assertEqual(r.status_code, 200)
        errors = json.loads(r.data)['errors']
        self.assertTrue(any('studentuser' in e for e in errors))

    def test_preview_warns_on_unknown_login(self):
        self.login('adminuser')
        yaml_blob = (
            "groups:\n"
            "  - name: a\n"
            "    display_name: A\n"
            "    members: [ghost]\n"
        )
        r = self.client.post('/admin/groups/yaml/preview',
                             data={'file': (io.BytesIO(bytes(yaml_blob, 'utf-8')), 'groups.yaml')},
                             content_type='multipart/form-data')
        warnings = json.loads(r.data)['warnings']
        self.assertTrue(any('ghost' in w for w in warnings))

    def test_preview_warns_on_roster_login_that_has_not_registered(self):
        self.login('adminuser')
        db.session.add(StudentWhitelist(login_id='pending'))
        db.session.commit()
        response = self.client.post('/admin/groups/yaml/preview', data={
            'file': (io.BytesIO(b"""
groups:
  - name: team-x
    display_name: Team X
    members: [studentuser, pending]
"""), 'groups.yaml')
        })
        self.assertEqual(response.status_code, 200, response.data)
        body = response.get_json()
        self.assertEqual(body['errors'], [])
        self.assertEqual(len(body['warnings']), 1)
        self.assertIn('pending', body['warnings'][0])
        self.assertIn('not registered', body['warnings'][0])
        self.assertIn('import again', body['warnings'][0])
        self.assertEqual(body['diff']['members_to_set_by_group']['team-x'], ['studentuser'])


class YamlApplyTestCase(GroupsRoutesBaseTestCase):
    def _import_yaml(self, payload, expected_status=200):
        preview = self.client.post('/admin/groups/yaml/preview', data={
            'file': (io.BytesIO(payload), 'groups.yaml'),
        })
        self.assertEqual(preview.status_code, 200, preview.data)
        plan = preview.get_json()
        if expected_status == 400:
            self.assertTrue(plan['errors'], plan)
        response = self.client.post('/admin/groups/yaml/apply', data={
            'file': (io.BytesIO(payload), 'groups.yaml'),
            'plan_token': plan['plan_token'],
        })
        self.assertEqual(response.status_code, expected_status, response.data)
        return plan, response.get_json()

    def _assert_unchanged_on_reimport(self, extra_fields):
        self.login('adminuser')
        payload = b"""
groups:
  - name: team-x
    display_name: Team X
    members: [studentuser]
""" + extra_fields
        self._import_yaml(payload)
        group_before = StudentGroup.query.one().to_dict()
        member_before = StudentGroupMember.query.one().to_dict()
        pair = [group_before['entry_vlan_tag'], group_before['internal_vlan_tag']]

        preview, result = self._import_yaml(payload)

        self.assertEqual(preview['diff']['vlan_allocations']['team-x'], pair)
        self.assertEqual(preview['diff']['groups_to_update'], [])
        self.assertEqual(result['updated'], [])
        self.assertEqual(StudentGroup.query.one().to_dict(), group_before)
        self.assertEqual(StudentGroupMember.query.one().to_dict(), member_before)

    def test_reimport_keeps_automatic_vlans_and_membership(self):
        self._assert_unchanged_on_reimport(b'')

    def test_reimport_keeps_explicit_vlans_and_membership(self):
        self._assert_unchanged_on_reimport(b'    entry_vlan_tag: 312\n    internal_vlan_tag: 412\n')

    def test_reimport_does_not_report_a_change_for_numeric_description(self):
        self._assert_unchanged_on_reimport(b'    description: 2026\n')

    def test_automatic_allocation_skips_vlans_held_by_active_koth_game(self):
        self.login('adminuser')
        db.session.add(KothGame(name='arena', deployment_group_name='arena-lab',
                                entry_vlan_tag=300, internal_vlan_tag=400,
                                status='active', is_active=True))
        db.session.commit()

        preview, _ = self._import_yaml(b'groups: [{name: team-x, display_name: Team X}]')

        self.assertEqual(preview['diff']['vlan_allocations']['team-x'], [301, 401])
        group = StudentGroup.query.one()
        self.assertEqual((group.entry_vlan_tag, group.internal_vlan_tag), (301, 401))

    def test_automatic_allocation_skips_only_protected_entry_tag(self):
        self.login('adminuser')
        record_verified_protection([300, 400])

        preview, _ = self._import_yaml(b'groups: [{name: team-x, display_name: Team X}]')

        self.assertEqual(preview['diff']['vlan_allocations']['team-x'], [301, 400])
        group = StudentGroup.query.one()
        self.assertEqual((group.entry_vlan_tag, group.internal_vlan_tag), (301, 400))

    def _assert_explicit_pair_refused(self, entry, internal, reason):
        preview, result = self._import_yaml(f"""
groups:
  - name: team-x
    display_name: Team X
    entry_vlan_tag: {entry}
    internal_vlan_tag: {internal}
""".encode(), expected_status=400)
        self.assertTrue(any(reason in e for e in preview['errors']), preview['errors'])
        self.assertEqual(result['errors'], preview['errors'])
        self.assertIsNone(StudentGroup.query.filter_by(name='team-x').first())

    def test_explicit_pair_refuses_another_groups_vlan_pair(self):
        self.login('adminuser')
        db.session.add(StudentGroup(name='team-y', display_name='Team Y',
                                    entry_vlan_tag=312, internal_vlan_tag=412))
        db.session.commit()

        self._assert_explicit_pair_refused(312, 412, 'VLAN')

    def test_explicit_pair_refuses_a_users_vlan(self):
        self.login('adminuser')
        self.student.internal_vlan_tag = 200
        db.session.commit()

        self._assert_explicit_pair_refused(300, 200, 'VLAN')

    def test_explicit_pair_refuses_tags_already_reserved_in_the_same_file(self):
        self.login('adminuser')

        preview, _ = self._import_yaml(b"""
groups:
  - name: team-y
    display_name: Team Y
  - name: team-x
    display_name: Team X
    entry_vlan_tag: 300
    internal_vlan_tag: 400
""", expected_status=400)

        self.assertTrue(any('team-x' in e and 'reserved' in e for e in preview['errors']))
        self.assertEqual(StudentGroup.query.count(), 0)

    def test_explicit_pair_refuses_protected_entry(self):
        self.login('adminuser')
        record_verified_protection([300])

        self._assert_explicit_pair_refused(300, 400, 'protected')

    def test_explicit_pair_refuses_invalid_or_equal_tags(self):
        self.login('adminuser')

        for entry, internal, reason in ((1, 400, '2-4094'), (300, 4095, '2-4094'),
                                        ('300.5', 400, '2-4094'), (300, 300, 'must differ')):
            with self.subTest(entry=entry, internal=internal):
                self._assert_explicit_pair_refused(entry, internal, reason)

    def test_membership_change_preserves_existing_member_record(self):
        self.login('adminuser')
        second = _mk_user('anotherstudent')
        db.session.add(second)
        db.session.commit()
        payload = b"""
groups:
  - name: team-x
    display_name: Team X
    members: [studentuser%s]
"""
        self._import_yaml(payload % b'')
        member_before = StudentGroupMember.query.filter_by(user_id=self.student.id).one().to_dict()

        preview, result = self._import_yaml(payload % b', anotherstudent')

        self.assertEqual([g['name'] for g in preview['diff']['groups_to_update']], ['team-x'])
        self.assertEqual(result['updated'], ['team-x'])
        members = {m.user_id: m.to_dict() for m in StudentGroupMember.query.all()}
        self.assertEqual(set(members), {self.student.id, second.id})
        self.assertEqual(members[self.student.id], member_before)

    def test_reimport_warns_and_does_not_assign_disabled_roster_login(self):
        self.login('adminuser')
        db.session.add(StudentWhitelist(login_id=self.student.login_id))
        db.session.commit()
        response = self.client.put(f'/admin/students/{self.student.id}', json={'disabled': True})
        self.assertEqual(response.status_code, 200, response.data)

        preview, result = self._import_yaml(b"""
groups:
  - name: team-x
    display_name: Team X
    members: [studentuser]
""")

        self.assertEqual(len(preview['warnings']), 1)
        self.assertIn('studentuser', preview['warnings'][0])
        self.assertIn('disabled', preview['warnings'][0])
        self.assertEqual(result['warnings'], preview['warnings'])
        self.assertEqual(preview['diff']['members_to_set_by_group']['team-x'], [])
        self.assertEqual(StudentGroupMember.query.count(), 0)
        with self.app.test_client() as student_client:
            response = student_client.post('/auth/login', data={
                'login_id': 'studentuser', 'password': 'pw',
            })
            self.assertEqual(response.status_code, 403, response.data)

    def test_reimport_preserves_disabled_students_existing_membership(self):
        self.login('adminuser')
        payload = b'groups: [{name: team-x, display_name: Team X, members: [studentuser]}]'
        self._import_yaml(payload)
        member_before = StudentGroupMember.query.one().to_dict()
        response = self.client.put(f'/admin/students/{self.student.id}', json={'disabled': True})
        self.assertEqual(response.status_code, 200, response.data)

        preview, result = self._import_yaml(payload)

        self.assertEqual(preview['diff']['members_to_set_by_group']['team-x'], ['studentuser'])
        self.assertEqual(result['updated'], [])
        self.assertEqual(StudentGroupMember.query.one().to_dict(), member_before)

    def test_apply_creates_groups_and_members(self):
        self.login('adminuser')
        yaml_blob = (
            "groups:\n"
            "  - name: team-x\n"
            "    display_name: Team X\n"
            "    members: [studentuser]\n"
        )
        prev = self.client.post('/admin/groups/yaml/preview',
                                data={'file': (io.BytesIO(bytes(yaml_blob, 'utf-8')), 'groups.yaml')},
                                content_type='multipart/form-data')
        self.assertEqual(prev.status_code, 200, prev.data)
        token = json.loads(prev.data)['plan_token']
        r = self.client.post('/admin/groups/yaml/apply',
                             data={'file': (io.BytesIO(bytes(yaml_blob, 'utf-8')), 'groups.yaml'),
                                   'plan_token': token},
                             content_type='multipart/form-data')
        self.assertEqual(r.status_code, 200, r.data)
        body = json.loads(r.data)
        self.assertEqual(len(body['created']), 1)
        self.assertEqual(StudentGroup.query.filter_by(name='team-x').count(), 1)

    def test_apply_rejects_stale_token(self):
        self.login('adminuser')
        yaml_blob = "groups:\n  - name: team-x\n    display_name: Team X\n"
        r = self.client.post('/admin/groups/yaml/apply',
                             data={'file': (io.BytesIO(bytes(yaml_blob, 'utf-8')), 'groups.yaml'),
                                   'plan_token': 'wrong-token'},
                             content_type='multipart/form-data')
        self.assertEqual(r.status_code, 409)

    def test_apply_refuses_when_errors(self):
        self.login('adminuser')
        # Bad slug (uppercase) triggers a build_plan validation error.
        yaml_blob = (
            "groups:\n"
            "  - name: TeamX\n"
            "    display_name: Team X\n"
        )
        prev = self.client.post('/admin/groups/yaml/preview',
                                data={'file': (io.BytesIO(bytes(yaml_blob, 'utf-8')), 'groups.yaml')},
                                content_type='multipart/form-data')
        token = json.loads(prev.data)['plan_token']
        r = self.client.post('/admin/groups/yaml/apply',
                             data={'file': (io.BytesIO(bytes(yaml_blob, 'utf-8')), 'groups.yaml'),
                                   'plan_token': token},
                             content_type='multipart/form-data')
        self.assertEqual(r.status_code, 400)


if __name__ == '__main__':
    unittest.main()
