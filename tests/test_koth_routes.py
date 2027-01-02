import unittest
from unittest.mock import patch

import pytest

from app import create_app, network_protection
from app.models import db, User, StudentGroup, KothGame
from tests.backends.fake_backend import StaticInventoryBackend
from tests.test_network_protection import record_verified_protection


class KothAdminRoutesTestCase(unittest.TestCase):
    def setUp(self):
        self.app = create_app(testing=True)
        self.app.config['SQLALCHEMY_DATABASE_URI'] = 'sqlite:///:memory:'
        self.client = self.app.test_client()
        self.ctx = self.app.app_context()
        self.ctx.push()
        db.create_all()
        from werkzeug.security import generate_password_hash
        self.admin = User(login_id='admin', password_hash=generate_password_hash('p'),
                          is_admin=True)
        self.student = User(login_id='stud', password_hash=generate_password_hash('p'))
        db.session.add_all([self.admin, self.student])
        db.session.add(StudentGroup(name='team-a-3.1', display_name='Team A'))
        db.session.add(StudentGroup(name='team-b-3.1', display_name='Team B'))
        db.session.commit()

    def tearDown(self):
        db.session.remove()
        db.drop_all()
        self.ctx.pop()

    def _login(self, user):
        with self.client.session_transaction() as s:
            s['user_id'] = user.id
            s['session_version'] = user.session_version

    def test_create_game_requires_admin(self):
        self._login(self.student)
        r = self.client.post('/koth/api/games', json={
            'name': 'g', 'deployment_group_name': 'd',
            'entry_vlan_tag': 550, 'internal_vlan_tag': 551,
            'team_group_ids': [],
        })
        self.assertEqual(r.status_code, 403)

    def test_create_game_succeeds(self):
        self._login(self.admin)
        r = self.client.post('/koth/api/games', json={
            'name': 'Spring KOTH', 'deployment_group_name': 'KOTH',
            'entry_vlan_tag': 550, 'internal_vlan_tag': 551,
            'team_group_ids': [g.id for g in StudentGroup.query.all()],
        })
        self.assertEqual(r.status_code, 201, r.data)
        body = r.get_json()
        self.assertEqual(body['game']['status'], 'draft')
        self.assertEqual(len(body['teams']), 2)
        self.assertIn(body['teams'][0]['color'], ['red', 'blue'])

    def test_create_game_handles_22_teams(self):
        # Regression for the 8-color-palette bottleneck: previously the
        # create_game route did `KOTH_TEAM_COLORS[i % len(KOTH_TEAM_COLORS)]`,
        # so the 9th team got "red" again and tripped UNIQUE(game_id, color).
        # 22 teams was the immediate classroom-rollout target; the palette
        # now has 24 entries and the modulo wrap is gone.
        from app.config import KOTH_TEAM_COLORS
        self._login(self.admin)
        # Need 22 student groups — the two from setUp plus 20 more.
        for i in range(20):
            db.session.add(StudentGroup(
                name=f'team-large-{i}-3.7', display_name=f'Team L{i}'))
        db.session.commit()
        all_group_ids = [g.id for g in StudentGroup.query.all()]
        self.assertEqual(len(all_group_ids), 22)

        r = self.client.post('/koth/api/games', json={
            'name': 'Spring 2027 Big', 'deployment_group_name': 'KOTH',
            'entry_vlan_tag': 555, 'internal_vlan_tag': 556,
            'team_group_ids': all_group_ids,
        })
        self.assertEqual(r.status_code, 201, r.data)
        body = r.get_json()
        self.assertEqual(len(body['teams']), 22)
        # All 22 colors must be distinct (the UNIQUE constraint enforces
        # this at the DB level too — we just want a friendly assertion if
        # someone shrinks the palette below 22 in a future change).
        colors = [t['color'] for t in body['teams']]
        self.assertEqual(len(set(colors)), 22, f'duplicate colors: {colors}')
        # Colors come from the palette in selection order.
        self.assertEqual(colors, KOTH_TEAM_COLORS[:22])

    def test_create_game_rejects_more_teams_than_colors(self):
        from app.config import KOTH_TEAM_COLORS
        self._login(self.admin)
        # Seed enough groups to exceed the palette by one.
        target = len(KOTH_TEAM_COLORS) + 1
        # We start with 2 from setUp; add the rest.
        for i in range(target - 2):
            db.session.add(StudentGroup(
                name=f'overflow-{i}-3.7', display_name=f'Overflow {i}'))
        db.session.commit()
        all_group_ids = [g.id for g in StudentGroup.query.all()]
        self.assertEqual(len(all_group_ids), target)

        r = self.client.post('/koth/api/games', json={
            'name': 'overflow', 'deployment_group_name': 'X',
            'entry_vlan_tag': 565, 'internal_vlan_tag': 566,
            'team_group_ids': all_group_ids,
        })
        self.assertEqual(r.status_code, 400, r.data)
        body = r.get_json()
        self.assertIn('too many teams', body['error'])
        self.assertEqual(body['max_teams'], len(KOTH_TEAM_COLORS))
        # No partial KothGame inserted.
        self.assertEqual(KothGame.query.count(), 0)

    def test_only_one_active_game(self):
        self._login(self.admin)
        g1 = KothGame(name='g1', deployment_group_name='x',
                      entry_vlan_tag=550, internal_vlan_tag=551,
                      status='active', is_active=True)
        db.session.add(g1)
        db.session.commit()
        r = self.client.post('/koth/api/games', json={
            'name': 'g2', 'deployment_group_name': 'y',
            'entry_vlan_tag': 560, 'internal_vlan_tag': 561,
            'team_group_ids': [],
        })
        self.assertEqual(r.status_code, 409)

    def test_create_after_ending_previous_game(self):
        # Regression: the original singleton index was UNIQUE(is_active),
        # which on MySQL also disallowed a second is_active=0 row. So once
        # any game ended (is_active=0), no further drafts could be created
        # — surfaced as `Duplicate entry '0' for key uq_koth_active_singleton`.
        # The fix uses an app-managed `active_singleton` column that is NULL
        # when inactive, so multiple ended/draft games coexist freely.
        self._login(self.admin)
        ended = KothGame(name='old', deployment_group_name='x',
                         entry_vlan_tag=550, internal_vlan_tag=551,
                         status='ended', is_active=False)
        db.session.add(ended); db.session.commit()
        another_draft = KothGame(name='leftover-draft', deployment_group_name='y',
                                 entry_vlan_tag=552, internal_vlan_tag=553,
                                 status='draft', is_active=False)
        db.session.add(another_draft); db.session.commit()
        # Now hit the route — it must succeed even with two existing
        # is_active=False rows already in the table.
        r = self.client.post('/koth/api/games', json={
            'name': 'fresh', 'deployment_group_name': 'z',
            'entry_vlan_tag': 560, 'internal_vlan_tag': 561,
            'team_group_ids': [],
        })
        self.assertEqual(r.status_code, 201, r.data)
        # The new create_game wipes prior 'ended' games before inserting the
        # fresh draft, so the ended row from above is gone. We expect:
        #   leftover-draft (status='draft', untouched) + fresh (status='draft')
        # = 2 rows total; the old 'old' (ended) game is wiped.
        self.assertEqual(KothGame.query.count(), 2)
        self.assertEqual(KothGame.query.filter_by(status='ended').count(), 0)

    def test_patch_settings(self):
        self._login(self.admin)
        g = KothGame(name='g', deployment_group_name='x',
                     entry_vlan_tag=550, internal_vlan_tag=551,
                     status='draft')
        db.session.add(g); db.session.commit()
        r = self.client.patch(f'/koth/api/games/{g.id}', json={
            'pause_other_deployments': True, 'show_scoreboard': False,
        })
        self.assertEqual(r.status_code, 200)
        db.session.refresh(g)
        self.assertTrue(g.pause_other_deployments)
        self.assertFalse(g.show_scoreboard)

    # -------------------------------------------------------------------
    # New: create_game wipes prior ended games (and their child rows)
    # -------------------------------------------------------------------
    def test_create_wipes_prior_ended_games(self):
        from app.models import KothBox, KothScoreSnapshot, KothClaimEvent, KothTeam
        self._login(self.admin)
        sg = StudentGroup.query.first()
        # Seed two ended games each with a snapshot + claim event child row.
        for i in range(2):
            g = KothGame(name=f'old-{i}', deployment_group_name='x',
                         entry_vlan_tag=600 + i*2, internal_vlan_tag=601 + i*2,
                         status='ended', is_active=False)
            db.session.add(g); db.session.flush()
            t = KothTeam(game_id=g.id, student_group_id=sg.id, color='red',
                         submission_token=f'tok-old-{i}', display_name='X')
            db.session.add(t); db.session.flush()
            db.session.add(KothScoreSnapshot(
                game_id=g.id, team_id=t.id, score=1.0, iteration=1))
            db.session.add(KothClaimEvent(
                game_id=g.id, team_id=t.id, event_type='claim'))
        db.session.commit()
        self.assertEqual(KothGame.query.filter_by(status='ended').count(), 2)
        self.assertEqual(KothScoreSnapshot.query.count(), 2)
        self.assertEqual(KothClaimEvent.query.count(), 2)

        r = self.client.post('/koth/api/games', json={
            'name': 'fresh', 'deployment_group_name': 'KOTH',
            'entry_vlan_tag': 550, 'internal_vlan_tag': 551,
            'team_group_ids': [],
        })
        self.assertEqual(r.status_code, 201, r.data)
        self.assertEqual(KothGame.query.filter_by(status='ended').count(), 0)
        self.assertEqual(KothScoreSnapshot.query.count(), 0)
        self.assertEqual(KothClaimEvent.query.count(), 0)
        # New draft survives
        self.assertEqual(KothGame.query.filter_by(status='draft').count(), 1)

    def test_create_wipe_deletes_vmrecords_too(self):
        # Per project policy, KOTH game history is not preserved across
        # games. The cascade-wipe must drop VMRecord rows too — both because
        # the admin doesn't want to see them in any history view AND because
        # vm_records.koth_game_id has an FK to koth_games.id with no ON
        # DELETE action, so leaving them blocks the parent delete with
        # MySQL errno 1451.
        #
        # Also covers a SECOND FK chain that bit us: koth_boxes.vm_record_id
        # also has no ON DELETE, so deleting VMRecord before KothBox blows
        # up the same way. The wipe must order KothBox before VMRecord.
        from app.models import VMRecord, KothBox
        from datetime import datetime, timedelta
        self._login(self.admin)
        ended = KothGame(name='old', deployment_group_name='x',
                         entry_vlan_tag=600, internal_vlan_tag=601,
                         status='ended', is_active=False)
        db.session.add(ended); db.session.flush()
        vm = VMRecord(
            vmid=9999, vm_name='koth-old-box1', vm_type='qemu', node='pve',
            template_name='x/box1', student_name='admin',
            memory=2048, cores=2, storage=20,
            koth_game_id=ended.id, destroyed=True,
            destroyed_at=datetime.now(),
            expires_at=datetime.now() + timedelta(days=1),
        )
        db.session.add(vm); db.session.flush()
        # KothBox referencing the VMRecord — this is what was missing in the
        # earlier test, and it's the FK chain that triggered the second 500.
        box = KothBox(game_id=ended.id, vm_record_id=vm.id, name='box1',
                      ips=['10.0.0.5'], services=[])
        db.session.add(box); db.session.commit()
        vm_id = vm.id
        box_id = box.id

        r = self.client.post('/koth/api/games', json={
            'name': 'fresh', 'deployment_group_name': 'KOTH',
            'entry_vlan_tag': 550, 'internal_vlan_tag': 551,
            'team_group_ids': [],
        })
        self.assertEqual(r.status_code, 201, r.data)
        # Ended game gone AND its KothBox + VMRecord gone — no history kept.
        self.assertEqual(KothGame.query.filter_by(status='ended').count(), 0)
        self.assertIsNone(db.session.get(VMRecord, vm_id),
                          "VMRecord for ended KOTH game must be wiped")
        self.assertIsNone(db.session.get(KothBox, box_id),
                          "KothBox for ended KOTH game must be wiped")

    def _ended_game_with_vm(self, destroyed):
        from app.models import VMRecord, KothBox
        from datetime import datetime, timedelta
        game = KothGame(name='old', deployment_group_name='x',
                        entry_vlan_tag=600, internal_vlan_tag=601,
                        status='ended', is_active=False)
        db.session.add(game); db.session.flush()
        vm = VMRecord(
            vmid=9998, vm_name='koth-old-box1', vm_type='qemu', node='pve',
            template_name='x/box1', student_name='admin',
            memory=2048, cores=2, storage=20,
            koth_game_id=game.id, destroyed=destroyed,
            destroyed_at=datetime.now() if destroyed else None,
            expires_at=datetime.now() + timedelta(days=1),
        )
        db.session.add(vm); db.session.flush()
        box = KothBox(game_id=game.id, vm_record_id=vm.id, name='box1',
                      ips=['10.0.0.5'], services=[])
        db.session.add(box); db.session.commit()
        return game.id, vm.id, box.id

    # Catches DELETE on an ended game returning 500 on MySQL: its destroyed
    # VMRecord rows (and their KothBox rows) still reference the game, and
    # neither FK has an ON DELETE action. Game history is not kept, as when
    # a new game wipes the ended ones.
    def test_delete_ended_game_removes_its_destroyed_vmrecords(self):
        from app.models import VMRecord, KothBox
        self._login(self.admin)
        game_id, vm_id, box_id = self._ended_game_with_vm(destroyed=True)
        r = self.client.delete(f'/koth/api/games/{game_id}')
        self.assertEqual(r.status_code, 200, r.data)
        db.session.expire_all()
        self.assertIsNone(db.session.get(KothGame, game_id))
        self.assertIsNone(db.session.get(VMRecord, vm_id))
        self.assertIsNone(db.session.get(KothBox, box_id))

    def test_delete_game_with_live_vms_is_a_conflict(self):
        from app.models import VMRecord
        self._login(self.admin)
        game_id, vm_id, _ = self._ended_game_with_vm(destroyed=False)
        r = self.client.delete(f'/koth/api/games/{game_id}')
        self.assertEqual(r.status_code, 409, r.data)
        self.assertIn('cleanup-vms', r.get_json()['error'])
        db.session.expire_all()
        self.assertIsNotNone(db.session.get(KothGame, game_id))
        self.assertIsNotNone(db.session.get(VMRecord, vm_id))

    def _create_next_game(self, entry=550, internal=551):
        return self.client.post('/koth/api/games', json={
            'name': 'fresh', 'deployment_group_name': 'KOTH',
            'entry_vlan_tag': entry, 'internal_vlan_tag': internal,
            'team_group_ids': [],
        })

    def _assert_kept(self, game_id, vm_id):
        from app.models import VMRecord
        db.session.expire_all()
        self.assertIsNotNone(db.session.get(KothGame, game_id))
        self.assertIsNotNone(db.session.get(VMRecord, vm_id))

    # Catches a new game wiping an ended game whose teardown failed: its
    # live VM records went with it, and nothing tracked the guests any more.
    def test_create_keeps_an_ended_game_whose_teardown_failed(self):
        self._login(self.admin)
        game_id, vm_id, _ = self._ended_game_with_vm(destroyed=False)
        r = self._create_next_game()
        self.assertEqual(r.status_code, 201, r.data)
        self._assert_kept(game_id, vm_id)

    # Catches a NULL `destroyed` read as destroyed.
    def test_a_null_destroyed_record_blocks_deletion(self):
        from app.models import VMRecord
        self._login(self.admin)
        game_id, vm_id, _ = self._ended_game_with_vm(destroyed=True)
        db.session.execute(db.update(VMRecord).where(VMRecord.id == vm_id)
                           .values(destroyed=None))
        db.session.commit()
        r = self.client.delete(f'/koth/api/games/{game_id}')
        self.assertEqual(r.status_code, 409, r.data)
        self.assertEqual(self._create_next_game().status_code, 201)
        self._assert_kept(game_id, vm_id)

    # Catches a create, or a DELETE, racing end_game: end_game commits
    # 'ended' and then tears the VMs down under the game lock, so the game
    # looks deletable to anyone who does not take that lock.
    def test_a_game_mid_teardown_is_neither_deleted_nor_wiped(self):
        from app.routes.koth_admin import _acquire_game_lock
        self._login(self.admin)
        game_id, vm_id, _ = self._ended_game_with_vm(destroyed=True)
        lock = _acquire_game_lock(game_id)
        try:
            r = self.client.delete(f'/koth/api/games/{game_id}')
            self.assertEqual(r.status_code, 409, r.data)
            self.assertEqual(self._create_next_game().status_code, 201)
            self._assert_kept(game_id, vm_id)
        finally:
            lock.release()
        self.assertEqual(self.client.delete(f'/koth/api/games/{game_id}').status_code, 200)

    # Catches a guest whose only trace is a pending survivor entry (its
    # record could not be committed) losing its game.
    def test_a_pending_survivor_entry_blocks_deletion(self):
        self._login(self.admin)
        game_id, vm_id, _ = self._ended_game_with_vm(destroyed=True)
        entry = {'vmid': 7777, 'vm_name': f'koth-{game_id}-box2', 'koth_game_id': game_id}
        with patch('app.untracked_survivors.pending_survivors', return_value=[entry]):
            r = self.client.delete(f'/koth/api/games/{game_id}')
            self.assertEqual(r.status_code, 409, r.data)
            self.assertIn('survivor', r.get_json()['error'])
            self.assertEqual(self._create_next_game().status_code, 201)
        self._assert_kept(game_id, vm_id)
        with patch('app.untracked_survivors.pending_survivors', side_effect=OSError('denied')):
            self.assertEqual(self.client.delete(f'/koth/api/games/{game_id}').status_code, 409)
        self._assert_kept(game_id, vm_id)

    # Catches a new game taking the VLANs of an ended game that still has
    # guests on them.
    def test_create_refuses_the_vlans_of_a_kept_ended_game(self):
        self._login(self.admin)
        game_id, vm_id, _ = self._ended_game_with_vm(destroyed=False)
        for entry, internal in ((600, 650), (650, 601)):
            r = self._create_next_game(entry, internal)
            self.assertEqual(r.status_code, 409, r.data)
            self.assertIn(f'(id {game_id})', r.get_json()['error'])
        self.assertEqual(KothGame.query.filter_by(name='fresh').count(), 0)
        self._assert_kept(game_id, vm_id)

    # Catches a group or another allocation taking the VLANs of an ended game
    # whose guests may still be on them.
    def test_an_ended_game_holds_its_vlans_until_its_vms_are_destroyed(self):
        from app.models import VMRecord
        from app.vlan_allocator import VlanInUse, _used_tags, validate_vlan_free
        game_id, vm_id, _ = self._ended_game_with_vm(destroyed=False)
        with self.assertRaises(VlanInUse):
            validate_vlan_free(601)
        self.assertTrue({600, 601} <= _used_tags())
        db.session.get(VMRecord, vm_id).destroyed = True
        db.session.commit()
        validate_vlan_free(601)
        self.assertFalse({600, 601} & _used_tags())

    def test_refresh_box_ips_populates_from_guest_agent(self):
        # Regression: KothBox.ips starts empty (VMRecord.ip_address is None
        # at clone time, before the VM has booted/got DHCP). Without an
        # IP-refresh path the source-IP claim verification has nothing to
        # match against and rejects every claim with 403.
        from datetime import datetime, timedelta
        from unittest.mock import patch
        from app.models import VMRecord, KothBox
        from app.routes.koth_admin import _refresh_box_ips
        self._login(self.admin)
        g = KothGame(name='g', deployment_group_name='x',
                     entry_vlan_tag=550, internal_vlan_tag=551,
                     status='active', is_active=True)
        db.session.add(g); db.session.flush()
        vm = VMRecord(
            vmid=9100, vm_name='koth-g-final-dc', vm_type='qemu', node='pve',
            template_name='x/final-dc', student_name=str(g.id),
            memory=2048, cores=2, storage=20,
            koth_game_id=g.id, destroyed=False,
            expires_at=datetime.now() + timedelta(days=1),
        )
        db.session.add(vm); db.session.flush()
        box = KothBox(game_id=g.id, vm_record_id=vm.id, name='final-dc',
                      ips=[], services=[])
        db.session.add(box); db.session.commit()
        # Mock guest-agent helper to return the box's "live" IPs. Both
        # names are lazily imported inside _refresh_box_ips, so patch at
        # the definition site, not the import site.
        with patch('app.routes.utils._get_vm_ip_addresses',
                   return_value=['10.151.2.160']), \
             patch('app.proxmox_service.get_proxmox_connection',
                   return_value=object()):
            updated = _refresh_box_ips(g.id)
        self.assertEqual(updated, 1)
        db.session.refresh(box)
        self.assertEqual(box.ips, ['10.151.2.160'])

    def test_refresh_box_ips_skips_destroyed_vms(self):
        # Don't waste a Proxmox round-trip on VMs that are already gone.
        from datetime import datetime, timedelta
        from unittest.mock import patch
        from app.models import VMRecord, KothBox
        from app.routes.koth_admin import _refresh_box_ips
        self._login(self.admin)
        g = KothGame(name='g', deployment_group_name='x',
                     entry_vlan_tag=552, internal_vlan_tag=553,
                     status='active', is_active=True)
        db.session.add(g); db.session.flush()
        vm = VMRecord(
            vmid=9200, vm_name='dead', vm_type='qemu', node='pve',
            template_name='x/dead', student_name=str(g.id),
            memory=2048, cores=2, storage=20,
            koth_game_id=g.id, destroyed=True,
            destroyed_at=datetime.now(),
            expires_at=datetime.now() + timedelta(days=1),
        )
        db.session.add(vm); db.session.flush()
        box = KothBox(game_id=g.id, vm_record_id=vm.id, name='dead',
                      ips=[], services=[])
        db.session.add(box); db.session.commit()
        with patch('app.routes.utils._get_vm_ip_addresses') as mock_ips, \
             patch('app.proxmox_service.get_proxmox_connection',
                   return_value=object()):
            _refresh_box_ips(g.id)
        mock_ips.assert_not_called()

    def test_destroy_game_vms_sweeps_stranded_proxmox_vms(self):
        # Regression: a SIGTERM'd deploy worker leaves VMs in Proxmox with
        # NO matching VMRecord row (the rows are inserted as each clone
        # completes; if the worker dies first, no record exists). The
        # cleanup helper now also sweeps Proxmox by name prefix to catch
        # these.
        from unittest.mock import patch
        from app.routes.koth_admin import _destroy_game_vms
        self._login(self.admin)
        g = KothGame(name='partial', deployment_group_name='x',
                     entry_vlan_tag=700, internal_vlan_tag=701,
                     status='deploying', is_active=False)
        db.session.add(g); db.session.commit()
        # No VMRecord rows — the SIGTERM happened before any landed.
        # Mock the Proxmox sweep to report two stranded VMs and assert
        # cleanup_vms is called with both.
        stranded = [
            {'vmid': 9501, 'node': 'pve', 'vm_type': 'qemu',
             'name': f'koth-{g.id}-final-dc'},
            {'vmid': 9502, 'node': 'pve2', 'vm_type': 'qemu',
             'name': f'koth-{g.id}-final-app-portal'},
        ]
        # The sweep reads the Proxmox backend's inventory through
        # koth_admin's get_backend.
        # cleanup_vms now returns the set of vmids actually destroyed;
        # simulate a successful cleanup by echoing back every attempted vmid.
        def fake_cleanup(payload, **_kwargs):
            return {item['vmid'] for item in payload}

        with patch('app.routes.koth_admin.get_backend',
                   return_value=StaticInventoryBackend(stranded)), \
             patch('app.routes.koth_admin.cleanup_vms', side_effect=fake_cleanup) as mock_cleanup:
            n = _destroy_game_vms(g.id)
        self.assertEqual(n, 2)
        mock_cleanup.assert_called_once()
        called_with = mock_cleanup.call_args[0][0]
        # Both stranded VMs must be in the cleanup payload.
        self.assertEqual({(v['vmid'], v['node']) for v in called_with},
                         {(9501, 'pve'), (9502, 'pve2')})
        self.assertEqual(
            {v['vmid']: v['vm_name'] for v in called_with},
            {
                9501: f'koth-{g.id}-final-dc',
                9502: f'koth-{g.id}-final-app-portal',
            },
        )

    def test_create_does_not_wipe_active_or_draft(self):
        self._login(self.admin)
        active = KothGame(name='live', deployment_group_name='x',
                          entry_vlan_tag=560, internal_vlan_tag=561,
                          status='active', is_active=True)
        draft = KothGame(name='pending', deployment_group_name='y',
                         entry_vlan_tag=562, internal_vlan_tag=563,
                         status='draft', is_active=False)
        db.session.add_all([active, draft]); db.session.commit()
        active_id, draft_id = active.id, draft.id

        r = self.client.post('/koth/api/games', json={
            'name': 'attempt', 'deployment_group_name': 'z',
            'entry_vlan_tag': 570, 'internal_vlan_tag': 571,
            'team_group_ids': [],
        })
        self.assertEqual(r.status_code, 409)
        # Pre-existing rows still present
        self.assertIsNotNone(db.session.get(KothGame, active_id))
        self.assertIsNotNone(db.session.get(KothGame, draft_id))

    # -------------------------------------------------------------------
    # New: duration_minutes accepted on create
    # -------------------------------------------------------------------
    def test_create_accepts_duration_minutes(self):
        self._login(self.admin)
        r = self.client.post('/koth/api/games', json={
            'name': 'a', 'deployment_group_name': 'KOTH',
            'entry_vlan_tag': 580, 'internal_vlan_tag': 581,
            'team_group_ids': [],
            'duration_minutes': 120,
        })
        self.assertEqual(r.status_code, 201, r.data)
        g1_id = r.get_json()['game']['id']
        g1 = db.session.get(KothGame, g1_id)
        self.assertEqual(g1.duration_minutes, 120)
        # Wipe + try null. Need to delete g1 first since it's a draft holding
        # the same VLANs (and create_game won't wipe drafts).
        db.session.delete(g1); db.session.commit()
        r2 = self.client.post('/koth/api/games', json={
            'name': 'b', 'deployment_group_name': 'KOTH',
            'entry_vlan_tag': 582, 'internal_vlan_tag': 583,
            'team_group_ids': [],
            'duration_minutes': None,
        })
        self.assertEqual(r2.status_code, 201, r2.data)
        g2 = db.session.get(KothGame, r2.get_json()['game']['id'])
        self.assertIsNone(g2.duration_minutes)

    def test_create_rejects_bad_duration(self):
        self._login(self.admin)
        base = {
            'name': 'a', 'deployment_group_name': 'KOTH',
            'entry_vlan_tag': 584, 'internal_vlan_tag': 585,
            'team_group_ids': [],
        }
        for bad in ('abc', 0, -5):
            r = self.client.post('/koth/api/games', json={**base, 'duration_minutes': bad})
            self.assertEqual(r.status_code, 400, f'bad value {bad!r}: {r.data}')

    # -------------------------------------------------------------------
    # New: PATCH duration / extend_minutes recompute ends_at
    # -------------------------------------------------------------------
    def _make_active_game(self, *, duration_minutes=60, started_at=None):
        from datetime import datetime
        g = KothGame(name='g', deployment_group_name='x',
                     entry_vlan_tag=590, internal_vlan_tag=591,
                     status='draft',
                     duration_minutes=duration_minutes)
        db.session.add(g); db.session.commit()
        # Flip to active manually so we don't run the full deploy path.
        g.status = 'active'
        g.is_active = True
        g.started_at = started_at or datetime.now()
        db.session.commit()
        return g

    def test_patch_extend_minutes_adds_to_duration(self):
        from datetime import timedelta
        self._login(self.admin)
        g = self._make_active_game(duration_minutes=60)
        started_at = g.started_at
        r = self.client.patch(f'/koth/api/games/{g.id}', json={'extend_minutes': 15})
        self.assertEqual(r.status_code, 200, r.data)
        db.session.refresh(g)
        self.assertEqual(g.duration_minutes, 75)
        expected = started_at + timedelta(minutes=75)
        self.assertIsNotNone(g.ends_at)
        self.assertAlmostEqual((g.ends_at - expected).total_seconds(), 0, delta=2)

    def test_patch_duration_minutes_recomputes_ends_at(self):
        from datetime import timedelta
        self._login(self.admin)
        g = self._make_active_game(duration_minutes=60)
        started_at = g.started_at
        r = self.client.patch(f'/koth/api/games/{g.id}', json={'duration_minutes': 30})
        self.assertEqual(r.status_code, 200, r.data)
        db.session.refresh(g)
        self.assertEqual(g.duration_minutes, 30)
        expected = started_at + timedelta(minutes=30)
        self.assertAlmostEqual((g.ends_at - expected).total_seconds(), 0, delta=2)

    def test_patch_extend_on_unlimited_starts_timebox(self):
        from datetime import timedelta
        self._login(self.admin)
        g = self._make_active_game(duration_minutes=None)
        started_at = g.started_at
        r = self.client.patch(f'/koth/api/games/{g.id}', json={'extend_minutes': 10})
        self.assertEqual(r.status_code, 200, r.data)
        db.session.refresh(g)
        self.assertEqual(g.duration_minutes, 10)
        expected = started_at + timedelta(minutes=10)
        self.assertAlmostEqual((g.ends_at - expected).total_seconds(), 0, delta=2)

    # -------------------------------------------------------------------
    # New: force-reset
    # -------------------------------------------------------------------
    def test_force_reset_unsticks_deploying(self):
        from unittest.mock import patch
        self._login(self.admin)
        g = KothGame(name='stuck', deployment_group_name='x',
                     entry_vlan_tag=592, internal_vlan_tag=593,
                     status='deploying', is_active=False)
        db.session.add(g); db.session.commit()
        # Mock the Proxmox stranded-VM sweep so the test doesn't hit the
        # real cluster (the helper is now invoked by _destroy_game_vms).
        with patch('app.routes.koth_admin.get_backend',
                   return_value=StaticInventoryBackend([])):
            r = self.client.post(f'/koth/api/games/{g.id}/force-reset')
        self.assertEqual(r.status_code, 200, r.data)
        body = r.get_json()
        self.assertEqual(body['destroyed_vms'], 0)
        db.session.refresh(g)
        self.assertEqual(g.status, 'draft')

    # Catches a reset that destroys the machines of a deploy that still works.
    def test_force_reset_is_refused_while_the_deploy_is_alive(self):
        from unittest.mock import patch
        from app.routes import koth_admin
        self._login(self.admin)
        g = KothGame(name='alive', deployment_group_name='x',
                     entry_vlan_tag=594, internal_vlan_tag=595,
                     status='deploying', is_active=False)
        db.session.add(g); db.session.commit()
        lock = koth_admin._acquire_game_lock(g.id)
        with patch.object(koth_admin, '_destroy_game_vms') as destroy:
            try:
                r = self.client.post(f'/koth/api/games/{g.id}/force-reset')
                self.assertEqual(r.status_code, 409)
                self.assertEqual(r.get_json()['error'], 'This game is still being deployed.')
                destroy.assert_not_called()
                db.session.refresh(g)
                self.assertEqual(g.status, 'deploying')
                self.assertTrue(koth_admin.game_lock_held(g.id))
            finally:
                lock.release()
            # The deploy is dead: nobody holds the lock any more. The reset
            # holds it for its own work and gives it back.
            destroy.side_effect = lambda game_id, blockers: int(koth_admin.game_lock_held(game_id))
            r = self.client.post(f'/koth/api/games/{g.id}/force-reset')
            self.assertEqual((r.status_code, r.get_json()['destroyed_vms']), (200, 1))
        db.session.refresh(g)
        self.assertEqual(g.status, 'draft')
        self.assertFalse(koth_admin.game_lock_held(g.id))

    # Catches a reset after a redeploy that was cut off: players kept the game,
    # it went on pausing other launches, and the next deploy doubled its boxes.
    def test_force_reset_also_ends_a_redeploy_that_was_cut_off(self):
        from datetime import datetime, timedelta
        from unittest.mock import patch
        from app import koth_scorer
        from app.koth_events import EventBus
        from app.models import KothBox, VMRecord
        from app.routes import koth_admin
        self._login(self.admin)
        g = KothGame(name='cut off', deployment_group_name='Proxmox KOTH',
                     entry_vlan_tag=594, internal_vlan_tag=595, status='deploying', is_active=True,
                     pause_other_deployments=True, started_at=datetime.now(),
                     ends_at=datetime.now() + timedelta(hours=1), duration_minutes=60)
        db.session.add(g)
        db.session.flush()
        old = VMRecord(vmid=9501, vm_name='box1', vm_type='qemu', node='pve', student_name='x',
                       template_name='Proxmox KOTH/box1', koth_game_id=g.id,
                       expires_at=datetime.now() + timedelta(hours=1))
        db.session.add(old)
        db.session.flush()
        db.session.add(KothBox(game_id=g.id, vm_record_id=old.id, name='box1', ips=['10.0.0.1']))
        db.session.commit()
        game_id = g.id
        self.assertFalse(self.client.get('/koth/api/games/current').get_json()['deploy_is_alive'])

        backend = StaticInventoryBackend([{'vmid': 9501, 'node': 'pve', 'vm_type': 'qemu',
                                           'name': f'koth-{game_id}-box1'}])
        bus = EventBus()
        listener = bus.subscribe()
        with patch.object(koth_scorer, 'event_bus', bus), \
                patch.object(koth_admin, 'get_backend', return_value=backend), \
                patch.object(koth_admin, 'cleanup_vms', return_value=set()):
            # The machine does not go away: nothing changes, and it can be tried again.
            r = self.client.post(f'/koth/api/games/{game_id}/force-reset')
            self.assertEqual(r.status_code, 409)
            self.assertIn('VM 9501 not confirmed gone', r.get_json()['error'])
            db.session.expire_all()
            self.assertEqual((g.status, g.is_active), ('deploying', True))
            self.assertEqual(listener.drain(0), [])

            backend.inventory.clear()
            r = self.client.post(f'/koth/api/games/{game_id}/force-reset')
            self.assertEqual(r.status_code, 200, r.data)
        db.session.expire_all()
        self.assertEqual((g.status, g.is_active, g.started_at, g.ends_at), ('draft', False, None, None))
        self.assertEqual([frame.partition('\n')[0] for frame in listener.drain(0)], ['event: game_ended'])
        self.assertEqual(self.client.get('/koth/api/state').status_code, 204)

        record = VMRecord(vmid=9502, vm_name='box1', vm_type='qemu', node='pve', student_name='x',
                          template_name='Proxmox KOTH/box1', koth_game_id=game_id,
                          expires_at=datetime.now() + timedelta(hours=1))
        db.session.add(record)
        db.session.commit()
        with patch.object(koth_admin, '_resolve_koth_group',
                          return_value=(proxmox_koth_catalog()['deployment_groups'][0], None)), \
                patch.object(koth_admin, 'deploy_bundle', return_value=[record]), \
                patch.object(koth_admin, '_start_scheduler'):
            r = self.client.post(f'/koth/api/games/{game_id}/deploy')
        self.assertEqual(r.status_code, 200, r.data)
        self.assertEqual(KothBox.query.filter_by(game_id=game_id).count(), 1)

    # Catches a reset that is done while a clone is still being made: until it
    # is finished it has no name that the cleanup could find.
    def test_force_reset_waits_for_a_launch_that_is_not_settled(self):
        import json
        from unittest.mock import patch
        from app.models import LaunchClaim
        from app.routes import koth_admin
        self._login(self.admin)
        games = [KothGame(name=name, deployment_group_name='x', entry_vlan_tag=tag,
                          internal_vlan_tag=tag + 1, status='deploying', is_active=False)
                 for name, tag in (('open', 594), ('settled', 596))]
        db.session.add_all(games)
        db.session.flush()
        open_id, settled_id = (game.id for game in games)
        entry = {'vmid': 9601, 'vm_name': f'koth-{open_id}-box1', 'vm_type': 'qemu', 'node': 'pve',
                 'koth_game_id': open_id}
        db.session.add(LaunchClaim(
            vmid=9601, backend='proxmox', deployment_id='d1', request_id='r1', student_name='koth',
            template_name='x/box1', entry=json.dumps(entry), sent_at=0))
        db.session.commit()
        unnamed = StaticInventoryBackend([{'vmid': 9601, 'node': 'pve', 'vm_type': 'qemu', 'name': None}])
        reset = '/koth/api/games/{}/force-reset'.format
        with patch.object(koth_admin, 'get_backend', return_value=unnamed):
            r = self.client.post(reset(open_id))
            self.assertEqual(r.status_code, 409, r.data)
            self.assertIn('9601', r.get_json()['error'])
            db.session.expire_all()
            self.assertEqual(db.session.get(KothGame, open_id).status, 'deploying')
            # Another game does not wait for it.
            self.assertEqual(self.client.post(reset(settled_id)).status_code, 200)

            LaunchClaim.query.delete()
            db.session.commit()
            self.assertEqual(self.client.post(reset(open_id)).status_code, 200)

    def test_force_reset_says_so_when_the_cleanup_breaks(self):
        from unittest.mock import patch
        from app.routes import koth_admin
        self._login(self.admin)
        g = KothGame(name='stuck', deployment_group_name='x', entry_vlan_tag=594,
                     internal_vlan_tag=595, status='deploying', is_active=False)
        db.session.add(g); db.session.commit()
        with patch.object(koth_admin, '_destroy_game_vms', side_effect=RuntimeError('secret detail')):
            r = self.client.post(f'/koth/api/games/{g.id}/force-reset')
        self.assertEqual(r.status_code, 409)
        self.assertNotIn('secret detail', r.get_json()['error'])
        db.session.expire_all()
        self.assertEqual(g.status, 'deploying')

    # Catches a question about one game that is answered after the game has
    # become something else.
    def test_a_game_in_another_state_refuses_what_was_asked_for(self):
        from app.models import KothFlag, KothTeam
        self._login(self.admin)
        draft = KothGame(name='draft', deployment_group_name='x', entry_vlan_tag=594,
                         internal_vlan_tag=595, status='draft')
        ended = KothGame(name='ended', deployment_group_name='x', entry_vlan_tag=596,
                         internal_vlan_tag=597, status='ended')
        db.session.add_all([draft, ended])
        db.session.flush()
        team = KothTeam(game_id=ended.id, student_group_id=StudentGroup.query.first().id, color='red',
                        submission_token='old-token', display_name='Red')
        flag = KothFlag(game_id=ended.id, name='f', value='v', points=1)
        db.session.add_all([team, flag])
        db.session.commit()
        url = '/koth/api/games'
        for answer in (self.client.post(f'{url}/{draft.id}/end'),
                       self.client.post(f'{url}/{ended.id}/deploy'),
                       self.client.post(f'{url}/{ended.id}/redeploy'),
                       self.client.post(f'{url}/{ended.id}/force-reset'),
                       self.client.post(f'{url}/{ended.id}/flags', json={'name': 'n', 'value': 'v'}),
                       self.client.patch(f'{url}/{ended.id}/flags/{flag.id}', json={'points': 9}),
                       self.client.delete(f'{url}/{ended.id}/flags/{flag.id}'),
                       self.client.post(f'{url}/{ended.id}/teams/{team.id}/rotate-token')):
            self.assertEqual(answer.status_code, 409, answer.data)
        db.session.expire_all()
        self.assertEqual((draft.status, team.submission_token, flag.points), ('draft', 'old-token', 1))

    def test_force_reset_rejects_non_deploying_games(self):
        self._login(self.admin)
        for status, is_active in [('draft', False), ('active', True), ('ended', False)]:
            g = KothGame(name=f'g-{status}', deployment_group_name='x',
                         entry_vlan_tag=600 + hash(status) % 50,
                         internal_vlan_tag=650 + hash(status) % 50,
                         status=status, is_active=is_active)
            db.session.add(g); db.session.commit()
            r = self.client.post(f'/koth/api/games/{g.id}/force-reset')
            self.assertEqual(r.status_code, 409, f'{status} should reject: {r.data}')
            # Restore so other iterations don't trip the active-singleton index
            if is_active:
                g.is_active = False
                db.session.commit()

    def test_force_reset_destroys_partial_vms(self):
        from datetime import datetime, timedelta
        from unittest.mock import patch
        from app.models import VMRecord
        self._login(self.admin)
        g = KothGame(name='partial', deployment_group_name='x',
                     entry_vlan_tag=540, internal_vlan_tag=541,
                     status='deploying', is_active=False)
        db.session.add(g); db.session.commit()
        vm = VMRecord(
            vmid=99001, vm_name='partial-box',
            vm_type='qemu', node='pve',
            template_name='KOTH/box1',
            student_name=str(g.id),
            memory=2048, cores=2, storage=20,
            koth_game_id=g.id,
            destroyed=False,
            expires_at=datetime.now() + timedelta(days=1),
        )
        db.session.add(vm); db.session.commit()

        # cleanup_vms now returns the set of vmids actually destroyed;
        # echo every attempted vmid back to simulate a successful cleanup.
        with patch('app.routes.koth_admin.cleanup_vms',
                   side_effect=lambda payload, **_: {item['vmid'] for item in payload}), \
             patch('app.routes.koth_admin.get_backend',
                   return_value=StaticInventoryBackend([])):
            r = self.client.post(f'/koth/api/games/{g.id}/force-reset')
        self.assertEqual(r.status_code, 200, r.data)
        body = r.get_json()
        self.assertEqual(body['destroyed_vms'], 1)
        db.session.refresh(vm)
        self.assertTrue(vm.destroyed)
        db.session.refresh(g)
        self.assertEqual(g.status, 'draft')

    # -------------------------------------------------------------------
    # New: single-flag add allowed in draft, rejected on ended
    # -------------------------------------------------------------------
    def test_add_flag_works_in_draft(self):
        from app.models import KothFlag
        self._login(self.admin)
        g = KothGame(name='draft-flag', deployment_group_name='x',
                     entry_vlan_tag=720, internal_vlan_tag=721,
                     status='draft', is_active=False)
        db.session.add(g); db.session.commit()
        r = self.client.post(f'/koth/api/games/{g.id}/flags', json={
            'name': 'F1', 'value': 'v1', 'points': 5,
        })
        self.assertEqual(r.status_code, 201, r.data)
        self.assertEqual(KothFlag.query.filter_by(game_id=g.id).count(), 1)

    def test_add_flag_rejected_on_ended_game(self):
        from app.models import KothFlag
        self._login(self.admin)
        g = KothGame(name='ended-flag', deployment_group_name='x',
                     entry_vlan_tag=722, internal_vlan_tag=723,
                     status='ended', is_active=False)
        db.session.add(g); db.session.commit()
        r = self.client.post(f'/koth/api/games/{g.id}/flags', json={
            'name': 'F1', 'value': 'v1', 'points': 5,
        })
        self.assertEqual(r.status_code, 409, r.data)
        body = r.get_json()
        self.assertIn('cannot add flags to an ended game', body['error'])
        self.assertEqual(KothFlag.query.filter_by(game_id=g.id).count(), 0)

    def test_current_game_returns_flags_and_boxes(self):
        # Regression: the admin UI lists existing flags from the
        # current_game payload (no separate fetch). Assert the payload
        # includes both the flags array (with name + box_name resolved)
        # and the minimal boxes array used by the edit-flag dropdown.
        from app.models import KothFlag, KothBox
        self._login(self.admin)
        g = KothGame(name='cur-payload', deployment_group_name='x',
                     entry_vlan_tag=730, internal_vlan_tag=731,
                     status='draft', is_active=False)
        db.session.add(g); db.session.flush()
        b = KothBox(game_id=g.id, name='final-dc', ips=['10.0.0.10'],
                    services=[])
        db.session.add(b); db.session.flush()
        db.session.add(KothFlag(game_id=g.id, name='Global F',
                                value='glob-uuid', points=5))
        db.session.add(KothFlag(game_id=g.id, name='DC root',
                                value='dc-uuid', points=10, box_id=b.id))
        db.session.commit()
        r = self.client.get('/koth/api/games/current')
        self.assertEqual(r.status_code, 200, r.data)
        body = r.get_json()
        self.assertEqual(len(body['flags']), 2)
        global_flag = next(f for f in body['flags'] if f['name'] == 'Global F')
        self.assertIsNone(global_flag['box_id'])
        self.assertIsNone(global_flag['box_name'])
        dc_flag = next(f for f in body['flags'] if f['name'] == 'DC root')
        self.assertEqual(dc_flag['box_id'], b.id)
        self.assertEqual(dc_flag['box_name'], 'final-dc')
        self.assertEqual(body['boxes'], [{'id': b.id, 'name': 'final-dc'}])

    def test_patch_flag_edits_fields(self):
        from app.models import KothFlag
        self._login(self.admin)
        g = KothGame(name='patch-flag', deployment_group_name='x',
                     entry_vlan_tag=740, internal_vlan_tag=741,
                     status='draft', is_active=False)
        db.session.add(g); db.session.flush()
        f = KothFlag(game_id=g.id, name='Old', value='old-val', points=5)
        db.session.add(f); db.session.commit()
        r = self.client.patch(f'/koth/api/games/{g.id}/flags/{f.id}', json={
            'name': 'New', 'value': 'new-val', 'points': 12,
        })
        self.assertEqual(r.status_code, 200, r.data)
        db.session.refresh(f)
        self.assertEqual(f.name, 'New')
        self.assertEqual(f.value, 'new-val')
        self.assertEqual(f.points, 12.0)

    def test_patch_flag_resolves_box_name(self):
        from app.models import KothFlag, KothBox
        self._login(self.admin)
        g = KothGame(name='patch-flag-box', deployment_group_name='x',
                     entry_vlan_tag=742, internal_vlan_tag=743,
                     status='draft', is_active=False)
        db.session.add(g); db.session.flush()
        b = KothBox(game_id=g.id, name='final-web', ips=[], services=[])
        db.session.add(b); db.session.flush()
        f = KothFlag(game_id=g.id, name='F', value='v', points=1)
        db.session.add(f); db.session.commit()
        r = self.client.patch(f'/koth/api/games/{g.id}/flags/{f.id}',
                              json={'box_name': 'final-web'})
        self.assertEqual(r.status_code, 200, r.data)
        db.session.refresh(f)
        self.assertEqual(f.box_id, b.id)
        # And clearing it back to global.
        r = self.client.patch(f'/koth/api/games/{g.id}/flags/{f.id}',
                              json={'box_name': None})
        self.assertEqual(r.status_code, 200, r.data)
        db.session.refresh(f)
        self.assertIsNone(f.box_id)

    def test_patch_flag_rejects_unknown_box_name(self):
        from app.models import KothFlag
        self._login(self.admin)
        g = KothGame(name='patch-flag-bad', deployment_group_name='x',
                     entry_vlan_tag=744, internal_vlan_tag=745,
                     status='draft', is_active=False)
        db.session.add(g); db.session.flush()
        f = KothFlag(game_id=g.id, name='F', value='v', points=1)
        db.session.add(f); db.session.commit()
        r = self.client.patch(f'/koth/api/games/{g.id}/flags/{f.id}',
                              json={'box_name': 'does-not-exist'})
        self.assertEqual(r.status_code, 400, r.data)
        db.session.refresh(f)
        self.assertIsNone(f.box_id)

    def test_patch_flag_rejects_negative_points(self):
        from app.models import KothFlag
        self._login(self.admin)
        g = KothGame(name='patch-flag-pts', deployment_group_name='x',
                     entry_vlan_tag=746, internal_vlan_tag=747,
                     status='draft', is_active=False)
        db.session.add(g); db.session.flush()
        f = KothFlag(game_id=g.id, name='F', value='v', points=1)
        db.session.add(f); db.session.commit()
        r = self.client.patch(f'/koth/api/games/{g.id}/flags/{f.id}',
                              json={'points': -3})
        self.assertEqual(r.status_code, 400, r.data)

    def test_patch_flag_rejected_on_ended_game(self):
        from app.models import KothFlag
        self._login(self.admin)
        g = KothGame(name='ended-edit', deployment_group_name='x',
                     entry_vlan_tag=748, internal_vlan_tag=749,
                     status='ended', is_active=False)
        db.session.add(g); db.session.flush()
        f = KothFlag(game_id=g.id, name='F', value='v', points=1)
        db.session.add(f); db.session.commit()
        r = self.client.patch(f'/koth/api/games/{g.id}/flags/{f.id}',
                              json={'name': 'X'})
        self.assertEqual(r.status_code, 409, r.data)

    def test_rotate_token(self):
        self._login(self.admin)
        from app.models import KothTeam
        g = KothGame(name='g', deployment_group_name='x',
                     entry_vlan_tag=550, internal_vlan_tag=551, status='draft')
        db.session.add(g); db.session.commit()
        sg = StudentGroup.query.first()
        team = KothTeam(game_id=g.id, student_group_id=sg.id, color='red',
                        submission_token='old-3.1', display_name='A')
        db.session.add(team); db.session.commit()
        r = self.client.post(f'/koth/api/games/{g.id}/teams/{team.id}/rotate-token')
        self.assertEqual(r.status_code, 200)
        db.session.refresh(team)
        self.assertNotEqual(team.submission_token, 'old-3.1')


class KothDeployTestCase(unittest.TestCase):
    def setUp(self):
        self.app = create_app(testing=True)
        self.app.config['SQLALCHEMY_DATABASE_URI'] = 'sqlite:///:memory:'
        self.client = self.app.test_client()
        self.ctx = self.app.app_context(); self.ctx.push()
        db.create_all()
        from werkzeug.security import generate_password_hash
        self.admin = User(login_id='admin-deploy', password_hash=generate_password_hash('p'),
                          is_admin=True)
        db.session.add(self.admin); db.session.commit()

    def tearDown(self):
        db.session.remove(); db.drop_all(); self.ctx.pop()

    def _login(self, u):
        with self.client.session_transaction() as s:
            s['user_id'] = u.id
            s['session_version'] = u.session_version

    def test_deploy_links_box_for_nested_proxmox_name(self):
        from datetime import datetime, timedelta
        from app.models import VMRecord

        self._login(self.admin)
        game = KothGame(name='arena', deployment_group_name='Proxmox KOTH',
                        entry_vlan_tag=550, internal_vlan_tag=551, status='draft')
        db.session.add(game)
        db.session.commit()
        record_verified_protection([551])
        catalog = proxmox_koth_catalog()
        template = catalog['deployment_groups'][0]['templates'][0]
        template['proxmox'] = {'name': 'guest-name'}
        template['koth_services'] = [{'name': 'HTTPS', 'port': 443}]

        def clone(**_kwargs):
            record = VMRecord(vmid=9010, vm_name=f'koth-{game.id}-guest-name',
                              vm_type='qemu', node='pve', student_name=str(game.id),
                              template_name='Proxmox KOTH/guest-name', koth_game_id=game.id,
                              expires_at=datetime.now() + timedelta(hours=1))
            db.session.add(record)
            db.session.commit()
            return [record]

        with patch('app.routes.koth_admin.load_template_config', return_value=catalog), \
                patch('app.routes.koth_admin.deploy_bundle', side_effect=clone), \
                patch('app.routes.koth_admin._start_scheduler'):
            response = self.client.post(f'/koth/api/games/{game.id}/deploy')
        self.assertEqual(response.status_code, 200, response.data)
        box, = response.json['boxes']
        self.assertEqual(box['name'], 'box1')
        self.assertEqual(box['vm_record_id'], VMRecord.query.filter_by(vmid=9010).one().id)
        self.assertEqual(box['services'], [{'name': 'HTTPS', 'port': 443, 'status': 'closed'}])

    def test_deploy_clones_each_template(self):
        from unittest.mock import patch
        from app.models import KothBox, VMRecord
        from datetime import datetime, timedelta
        self._login(self.admin)
        g = KothGame(name='g', deployment_group_name='KOTH',
                     entry_vlan_tag=550, internal_vlan_tag=551, status='draft')
        db.session.add(g); db.session.commit()
        record_verified_protection([551])  # the apply script verified the arena's internal VLAN
        fake_cfg = {'deployment_groups': [{
            'display_name': 'KOTH', 'enabled': True, 'koth_mode': True,
            'uptime_minutes': 240,
            'templates': [
                {'name': 'box1', 'type': 'qemu',
                 'memory': 2048, 'cores': 2,
                 'koth_services': [{'name': 'SSH', 'port': 22}],
                 'template_locations': {'pve': 9501, 'pve2': 9601}},
                {'name': 'box2', 'type': 'qemu',
                 'memory': 2048, 'cores': 2,
                 'template_locations': {'pve': 9502, 'pve2': 9602}},
            ],
        }]}
        # Stub deploy_bundle so we don't touch Proxmox; just synthesize the
        # VMRecords the real call would have produced. KOTH's deploy() does
        # not depend on the orchestration internals, only on the returned
        # records.
        def fake_deploy_bundle(**kw):
            recs = []
            for i, t in enumerate(kw['templates']):
                rec = VMRecord(
                    vmid=9000 + i,
                    vm_name=f"koth-{kw['koth_game_id']}-{t['name']}",
                    vm_type=t.get('type', 'qemu'),
                    node='pve',
                    template_name=f"{kw['deployment_group_name']}/{t['name']}",
                    student_name=kw['owning_identifier'],
                    memory=t.get('memory', 2048),
                    cores=t.get('cores', 2),
                    storage=t.get('storage', 20),
                    koth_game_id=kw['koth_game_id'],
                    is_entry_point=t.get('entry_point', False),
                    expires_at=datetime.now() + timedelta(days=1),
                )
                db.session.add(rec)
                db.session.commit()
                recs.append(rec)
            return recs
        with patch('app.routes.koth_admin.load_template_config', return_value=fake_cfg), \
             patch('app.routes.koth_admin.deploy_bundle', side_effect=fake_deploy_bundle), \
             patch('app.routes.koth_admin._start_scheduler'):
            r = self.client.post(f'/koth/api/games/{g.id}/deploy')
        self.assertEqual(r.status_code, 200, r.data)
        db.session.refresh(g)
        self.assertEqual(g.status, 'active')
        self.assertTrue(g.is_active)
        boxes = KothBox.query.filter_by(game_id=g.id).all()
        self.assertEqual(sorted(b.name for b in boxes), ['box1', 'box2'])
        # Box1 should have its koth_services configured (status defaults to 'closed')
        b1 = next(b for b in boxes if b.name == 'box1')
        self.assertEqual(b1.services, [{'name': 'SSH', 'port': 22, 'status': 'closed'}])
        # Layout positions assigned
        for b in boxes:
            self.assertIsNotNone(b.position)
            self.assertIn('x', b.position)
            self.assertIn('y', b.position)


# --- KOTH is Proxmox-only ----------------------------------------------------

def cloud_koth_catalog():
    return {'deployment_groups': [{
        'display_name': 'Cloud KOTH', 'enabled': True, 'koth_mode': True,
        'backend': 'aws', 'uptime_minutes': 240,
        'templates': [{'name': 'box1', 'entry_point': True,
                       'aws': {'image_id': 'ami-placeholder',
                               'instance_type': 't3.micro', 'disk_gb': 20}}],
    }]}


def proxmox_koth_catalog():
    return {'deployment_groups': [{
        'display_name': 'Proxmox KOTH', 'enabled': True, 'koth_mode': True,
        'uptime_minutes': 240,
        'templates': [{'name': 'box1', 'type': 'qemu', 'memory': 2048, 'cores': 2,
                       'template_locations': {'pve': 9501}}],
    }]}


@pytest.fixture
def admin_client(app):
    with app.app_context():
        admin = User(login_id='koth-admin', is_admin=True, session_version=1)
        admin.set_password('Correct-Horse-9')
        db.session.add(admin)
        db.session.commit()
        user_id = admin.id
    client = app.test_client()
    with client.session_transaction() as session:
        session['user_id'] = user_id
        session['session_version'] = 1
    return client


def _commit_game(app, name, status='draft'):
    with app.app_context():
        game = KothGame(name=name, deployment_group_name=name,
                        entry_vlan_tag=350, internal_vlan_tag=450, status=status)
        db.session.add(game)
        db.session.commit()
        return game.id


@pytest.fixture
def cloud_koth_game(app):
    return _commit_game(app, 'Cloud KOTH')


# Catches a start of the portal that hides a deploy it has lost: as a draft, the
# game would be deployed again beside the machines that are still there.
@pytest.mark.parametrize('is_active', [False, True])
def test_a_restart_leaves_a_lost_deploy_to_the_reset(tmp_path, is_active):
    settings = {'SQLALCHEMY_DATABASE_URI': f'sqlite:///{tmp_path}/portal.db'}
    before = create_app(testing=True, test_config=settings)
    with before.app_context():
        db.create_all()
    game_id = _commit_game(before, 'Lost', status='deploying')
    with before.app_context():
        db.session.get(KothGame, game_id).is_active = is_active
        db.session.commit()
        db.engine.dispose()

    after = create_app(testing=True, test_config={**settings, 'TESTING': False},
                       check_vlan_layout=False)
    with after.app_context():
        assert db.session.get(KothGame, game_id).status == 'deploying'
        db.session.remove()
        db.engine.dispose()


# Catches cloud KOTH reaching deploy and guest-agent claim reads.
def test_koth_cloud_group_is_refused_before_deploy_bundle(app, admin_client, cloud_koth_game):
    attempted = []
    with patch('app.routes.koth_admin.load_template_config',
               return_value=cloud_koth_catalog()), patch(
            'app.routes.koth_admin.deploy_bundle',
            side_effect=lambda **kwargs: attempted.append(kwargs) or []):
        response = admin_client.post(f'/koth/api/games/{cloud_koth_game}/deploy')
    assert response.status_code == 400
    assert attempted == []
    with app.app_context():
        assert db.session.get(KothGame, cloud_koth_game).status == 'draft'


# Catches a cloud KOTH redeploy tearing down the game before it is refused.
def test_koth_cloud_group_redeploy_is_refused_before_teardown(app, admin_client):
    game_id = _commit_game(app, 'Cloud KOTH', status='active')
    attempted = []
    with patch('app.routes.koth_admin.load_template_config',
               return_value=cloud_koth_catalog()), patch(
            'app.routes.koth_admin.deploy_bundle',
            side_effect=lambda **kwargs: attempted.append(kwargs) or []), patch(
            'app.routes.koth_admin._destroy_game_vms',
            side_effect=lambda game: attempted.append(game) or 0):
        response = admin_client.post(f'/koth/api/games/{game_id}/redeploy')
    assert response.status_code == 400
    assert attempted == []
    with app.app_context():
        assert db.session.get(KothGame, game_id).status == 'active'


@pytest.mark.parametrize('blocked_by', ['vm', 'inventory', 'post_inventory', 'late_vm'])
def test_redeploy_requires_confirmed_empty_arena(app, admin_client, blocked_by):
    from datetime import datetime, timedelta
    from app.models import VMRecord

    game_id = _commit_game(app, 'Proxmox KOTH', status='active')
    with app.app_context():
        db.session.get(KothGame, game_id).is_active = True
        record_verified_protection([450])
        for vmid in (9501, 9502):
            db.session.add(VMRecord(
                vmid=vmid, vm_name=f'koth-{game_id}-box{vmid}', vm_type='qemu',
                node='pve', template_name='Proxmox KOTH/box', student_name=str(game_id),
                koth_game_id=game_id, expires_at=datetime.now() + timedelta(hours=1),
            ))
        db.session.commit()
    old_guests = [{'vmid': vmid, 'node': 'pve', 'vm_type': 'qemu',
                   'name': f'koth-{game_id}-box{vmid}'} for vmid in (9501, 9502)]
    retry = False
    reads = 0

    def inventory():
        nonlocal reads
        reads += 1
        if not retry and (blocked_by == 'inventory' or
                          (blocked_by == 'post_inventory' and reads == 2)):
            raise RuntimeError('inventory offline')
        if retry:
            rows = []
        elif reads == 1:
            rows = old_guests
        else:
            rows = [old_guests[-1]]
        return StaticInventoryBackend(rows).list_managed()

    def cleanup(infos, **_kwargs):
        return {vm['vmid'] for vm in infos
                if vm['vmid'] != 9502 or retry or blocked_by != 'vm'}

    with patch('app.routes.koth_admin.load_template_config',
               return_value=proxmox_koth_catalog()), \
            patch('app.routes.koth_admin.get_backend') as backend, \
            patch('app.routes.koth_admin.cleanup_vms', side_effect=cleanup), \
            patch('app.routes.koth_admin.deploy_bundle', return_value=[]) as clone:
        backend.return_value.list_managed.side_effect = inventory
        response = admin_client.post(f'/koth/api/games/{game_id}/redeploy')
        assert response.status_code == 409, response.data
        assert ('inventory' if 'inventory' in blocked_by else '9502') in response.json['error']
        clone.assert_not_called()
        with app.app_context():
            assert db.session.get(KothGame, game_id).status == 'active'
            if blocked_by == 'vm':
                assert not VMRecord.query.filter_by(vmid=9502).one().destroyed
        retry = True
        response = admin_client.post(f'/koth/api/games/{game_id}/redeploy')
    assert response.status_code == 200, response.data
    clone.assert_called_once()


# Catches a redeploy cloning beside a guest an earlier failed redeploy left,
# which only the survivor file knows: by its game, its name, or its VMID while
# Proxmox lists it under another name.
@pytest.mark.parametrize('entry', [
    {'vmid': 9502, 'vm_name': 'renamed', 'koth_game_id': 'this'},
    {'vmid': 9502, 'vm_name': 'koth-{game}-box'},
    {'vmid': 9501, 'vm_name': 'renamed'},
    None,
], ids=['game', 'name', 'vmid', 'unreadable'])
def test_redeploy_waits_for_a_pending_survivor(app, admin_client, entry):
    import json
    import os
    from datetime import datetime, timedelta
    from app.models import VMRecord

    game_id = _commit_game(app, 'Proxmox KOTH', status='active')
    with app.app_context():
        db.session.get(KothGame, game_id).is_active = True
        record_verified_protection([450])
        db.session.add(VMRecord(
            vmid=9501, vm_name=f'koth-{game_id}-box', vm_type='qemu', node='pve',
            template_name='arena/box', student_name=str(game_id), koth_game_id=game_id,
            expires_at=datetime.now() + timedelta(hours=1)))
        db.session.commit()
    path = os.environ['UNTRACKED_SURVIVORS_FILE']
    if entry is None:
        os.makedirs(path)
    else:
        entry = dict(entry, vm_name=entry['vm_name'].format(game=game_id))
        if 'koth_game_id' in entry:
            entry['koth_game_id'] = game_id
        with open(path, 'w', encoding='utf-8') as handle:
            handle.write(json.dumps({
                'node': 'pve', 'vm_type': 'qemu', 'backend': 'proxmox', **entry}) + '\n')
    backend = StaticInventoryBackend([{'vmid': 9501, 'node': 'pve', 'vm_type': 'qemu',
                                       'name': f'koth-{game_id}-box'}])

    def cleanup(infos, **_kwargs):
        backend.inventory.clear()
        return {info['vmid'] for info in infos}

    with patch('app.routes.koth_admin.load_template_config',
               return_value=proxmox_koth_catalog()), \
            patch('app.routes.koth_admin.get_backend', return_value=backend), \
            patch('app.routes.koth_admin.cleanup_vms', side_effect=cleanup) as teardown, \
            patch('app.routes.koth_admin.deploy_bundle', return_value=[]) as clone:
        response = admin_client.post(f'/koth/api/games/{game_id}/redeploy')
        assert response.status_code == 409, response.data
        assert not teardown.called and not clone.called
        with app.app_context():
            assert db.session.get(KothGame, game_id).status == 'active'
        # The game can still be ended.
        response = admin_client.post(f'/koth/api/games/{game_id}/end')
        assert response.status_code == 200, response.data
        assert teardown.called


# Catches the activation and a visibility change each waiting for a lock the
# other holds: the activation has written the game's row but not committed.
def test_visibility_patch_and_activation_do_not_wait_for_each_other(app, admin_client):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event, current_thread
    from sqlalchemy import event

    game_id = _commit_game(app, 'Proxmox KOTH')
    activating = current_thread()
    patch_is_writing = Event()

    def watch(_conn, _cursor, statement, *_args):
        if (statement.startswith('UPDATE koth_games')
                and current_thread() is not activating):
            patch_is_writing.set()

    with app.app_context():
        record_verified_protection([450])
        event.listen(db.engine, 'before_cursor_execute', watch)
    with ThreadPoolExecutor(1) as pool:
        answers = []

        def change_visibility(_game):
            answers.append(pool.submit(
                admin_client.patch, f'/koth/api/games/{game_id}',
                json={'show_scoreboard': False}))
            assert patch_is_writing.wait(timeout=5)

        with patch('app.routes.koth_admin.load_template_config',
                   return_value=proxmox_koth_catalog()), \
                patch('app.routes.koth_admin.deploy_bundle', return_value=[]), \
                patch('app.routes.koth_admin._start_scheduler',
                      side_effect=change_visibility):
            response = admin_client.post(f'/koth/api/games/{game_id}/deploy')
        assert response.status_code == 200, response.data
        assert answers[0].result(timeout=10).status_code == 200
    with app.app_context():
        game = db.session.get(KothGame, game_id)
        assert (game.status, game.show_scoreboard) == ('active', False)


def test_deploy_with_failed_scheduler_does_not_activate_game(app, admin_client):
    game_id = _commit_game(app, 'Proxmox KOTH')
    with app.app_context():
        record_verified_protection([450])

    with patch('app.routes.koth_admin.load_template_config', return_value=proxmox_koth_catalog()), \
            patch('app.routes.koth_admin.get_backend', return_value=StaticInventoryBackend([])), \
            patch('app.routes.koth_admin.deploy_bundle', return_value=[]), \
            patch('apscheduler.schedulers.background.BackgroundScheduler.start',
                  side_effect=RuntimeError('scorer failed to start')):
        response = admin_client.post(f'/koth/api/games/{game_id}/deploy')

    assert response.status_code == 500
    with app.app_context():
        game = db.session.get(KothGame, game_id)
        assert game.status == 'draft'
        assert not game.is_active


def test_redeploy_accepts_inventory_absence_without_cleanup_success(app, admin_client):
    from datetime import datetime, timedelta
    from app.models import VMRecord

    game_id = _commit_game(app, 'Proxmox KOTH', status='active')
    with app.app_context():
        game = db.session.get(KothGame, game_id)
        game.is_active = True
        record_verified_protection([450])
        db.session.add(VMRecord(
            vmid=9501, vm_name=f'koth-{game_id}-box', vm_type='qemu', node='pve',
            template_name='failed-deploy-leftover/arena/box', student_name='arena',
            koth_game_id=game_id, expires_at=datetime.now() - timedelta(minutes=1),
        ))
        db.session.commit()
    backend = StaticInventoryBackend([{'vmid': 9501, 'node': 'pve', 'vm_type': 'qemu',
                                       'name': f'koth-{game_id}-box'}])

    def cleanup(_infos, **_kwargs):
        backend.inventory.clear()
        return set()

    with patch('app.routes.koth_admin.load_template_config', return_value=proxmox_koth_catalog()), \
            patch('app.routes.koth_admin.get_backend', return_value=backend), \
            patch('app.routes.koth_admin.cleanup_vms', side_effect=cleanup), \
            patch('app.routes.koth_admin.deploy_bundle', return_value=[]):
        response = admin_client.post(f'/koth/api/games/{game_id}/redeploy')
    assert response.status_code == 200, response.data
    with app.app_context():
        assert VMRecord.query.filter_by(vmid=9501).one().destroyed


def test_inactive_game_settings_and_end_leave_running_scorer_unchanged(app, admin_client):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier
    from app import koth_scorer

    previous_id = _commit_game(app, 'Previous', status='ended')
    current_id = _commit_game(app, 'Current', status='active')
    with app.app_context():
        current = db.session.get(KothGame, current_id)
        current.is_active = True
        current.scan_interval_sec = 31
        db.session.commit()
    gate = Barrier(2)

    def update_previous():
        gate.wait(timeout=3)
        return admin_client.patch(f'/koth/api/games/{previous_id}',
                                  json={'scan_interval_sec': 2})

    def end_previous():
        gate.wait(timeout=3)
        return admin_client.post(f'/koth/api/games/{previous_id}/end')

    def interval():
        scheduler = koth_scorer._scheduler
        assert scheduler is not None, 'the current game lost its scorer'
        return scheduler.get_job('koth_tick').trigger.interval.total_seconds()

    try:
        koth_scorer.start_scheduler(app)
        with patch('app.routes.koth_admin.get_backend', return_value=StaticInventoryBackend([])):
            assert admin_client.patch(f'/koth/api/games/{previous_id}', json={
                'scan_interval_sec': 2,
            }).status_code == 200
            assert interval() == 31
            assert admin_client.post(f'/koth/api/games/{previous_id}/end').status_code == 200
            assert interval() == 31

            with ThreadPoolExecutor(2) as pool:
                update = pool.submit(update_previous)
                end = pool.submit(end_previous)
                assert update.result(timeout=5).status_code in (200, 409)
                assert end.result(timeout=5).status_code in (200, 409)
        assert interval() == 31
        response = admin_client.patch(f'/koth/api/games/{current_id}',
                                      json={'scan_interval_sec': 23})
        assert response.status_code == 200, response.data
        assert interval() == 23
    finally:
        koth_scorer.stop_scheduler()


# Catches KOTH deploy/redeploy leaving the backend to deploy_bundle's default.
@pytest.mark.parametrize('action,status', [('deploy', 'draft'), ('redeploy', 'active')])
def test_koth_deploys_name_proxmox_explicitly(app, admin_client, action, status):
    game_id = _commit_game(app, 'Proxmox KOTH', status=status)
    with app.app_context():
        record_verified_protection([450])
    with patch('app.routes.koth_admin.load_template_config',
               return_value=proxmox_koth_catalog()), patch(
            'app.routes.koth_admin.deploy_bundle', return_value=[]) as deploy, patch(
            'app.routes.koth_admin._destroy_game_vms', return_value=0), patch(
            'app.routes.koth_admin._start_scheduler'):
        response = admin_client.post(f'/koth/api/games/{game_id}/{action}')
    assert response.status_code == 200, response.data
    assert deploy.call_args.kwargs['backend_name'] == 'proxmox'


# Catches an arena deploying, or redeploying after a teardown, before the
# jumpbox drop and the narrowed policy for its internal VLAN are verified:
# players would reach the internal boxes straight from the VPN.
@pytest.mark.parametrize('action,status', [('deploy', 'draft'), ('redeploy', 'active')])
def test_koth_deploy_waits_until_its_internal_vlan_is_protected(app, admin_client, action, status):
    game_id = _commit_game(app, 'Proxmox KOTH', status=status)
    with patch('app.routes.koth_admin.load_template_config',
               return_value=proxmox_koth_catalog()), patch(
            'app.routes.koth_admin.deploy_bundle', return_value=[]) as deploy, patch(
            'app.routes.koth_admin._destroy_game_vms', return_value=0) as destroy, patch(
            'app.routes.koth_admin._start_scheduler'):
        response = admin_client.post(f'/koth/api/games/{game_id}/{action}')
    assert response.status_code == 409, response.data
    assert '450' in response.get_json()['error']
    assert 'apply_headscale_policy.sh' in response.get_json()['error']
    assert not deploy.called and not destroy.called
    with app.app_context():
        assert db.session.get(KothGame, game_id).status == status


@pytest.mark.parametrize('action,status', [('deploy', 'draft'), ('redeploy', 'active')])
def test_koth_refuses_jumpbox_drift_at_lock_acquisition(app, admin_client, action, status):
    from app.routes import koth_admin

    game_id = _commit_game(app, 'Proxmox KOTH', status=status)
    with app.app_context():
        record_verified_protection([450])

    acquire = koth_admin._acquire_game_lock

    def acquire_after_drift(game_id):
        with app.app_context():
            snapshot = network_protection.snapshot()
            network_protection.refresh(snapshot["revision"], snapshot["observed_at"],
                                       'a' * 64, 'b' * 64, None,
                                       readable=True, jumpbox_check_passed=False)
        return acquire(game_id)

    with patch.object(koth_admin, '_acquire_game_lock', side_effect=acquire_after_drift), \
            patch.object(koth_admin, 'load_template_config', return_value=proxmox_koth_catalog()), \
            patch.object(koth_admin, 'deploy_bundle') as deploy, \
            patch.object(koth_admin, '_destroy_game_vms') as destroy:
        response = admin_client.post(f'/koth/api/games/{game_id}/{action}')
    assert response.status_code == 409
    assert 'staff-only SSH filter' in response.json['error']
    assert not deploy.called and not destroy.called
    with app.app_context():
        assert db.session.get(KothGame, game_id).status == status


def test_visibility_patch_succeeds_while_redeploy_holds_game_lock(app, admin_client):
    game_id = _commit_game(app, 'Proxmox KOTH', status='active')
    with app.app_context():
        db.session.get(KothGame, game_id).is_active = True
        record_verified_protection([450])
        db.session.commit()

    def clone(**_kwargs):
        with app.app_context():
            response = admin_client.patch(f'/koth/api/games/{game_id}', json={
                'show_scoreboard': False, 'show_network_map': False,
            })
            assert response.status_code == 200, response.data
        return []

    with patch('app.routes.koth_admin.load_template_config', return_value=proxmox_koth_catalog()), \
            patch('app.routes.koth_admin.get_backend', return_value=StaticInventoryBackend([])), \
            patch('app.routes.koth_admin.deploy_bundle', side_effect=clone):
        response = admin_client.post(f'/koth/api/games/{game_id}/redeploy')
    assert response.status_code == 200, response.data
    assert response.json['game']['show_scoreboard'] is False
    assert response.json['game']['show_network_map'] is False


# Catches a new game taking an entry VLAN the jumpbox still drops (an ended
# game's or deleted group's internal VLAN before the next verified apply).
def test_koth_game_cannot_take_a_protected_entry_vlan(app, admin_client):
    with app.app_context():
        record_verified_protection([351])
    with patch('app.routes.koth_admin.get_koth_defaults', return_value={}):
        response = admin_client.post('/koth/api/games', json={
            'name': 'Arena', 'deployment_group_name': 'Proxmox KOTH',
            'entry_vlan_tag': 351, 'internal_vlan_tag': 451})
    assert response.status_code == 409, response.data
    assert 'protected' in response.get_json()['error']
    with app.app_context():
        assert KothGame.query.count() == 0
