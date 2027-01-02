import time
import unittest
from unittest.mock import patch

from app import create_app, koth_scorer
from app.koth_events import EventBus
from app.models import db, User, StudentGroup, KothGame


class KothPlayerRoutesTestCase(unittest.TestCase):
    def setUp(self):
        self.app = create_app(testing=True)
        self.app.config['SQLALCHEMY_DATABASE_URI'] = 'sqlite:///:memory:'
        self.client = self.app.test_client()
        self.ctx = self.app.app_context()
        self.ctx.push()
        db.create_all()
        from werkzeug.security import generate_password_hash
        from app.models import StudentGroupMember, KothTeam
        self.student = User(login_id='stud-3.2',
                            password_hash=generate_password_hash('p'))
        self.outsider = User(login_id='out-3.2',
                             password_hash=generate_password_hash('p'))
        db.session.add_all([self.student, self.outsider])
        sg = StudentGroup(name='team-a-3.2', display_name='Team A')
        db.session.add(sg)
        db.session.commit()
        db.session.add(StudentGroupMember(group_id=sg.id, user_id=self.student.id))
        self.game = KothGame(name='g', deployment_group_name='x',
                             entry_vlan_tag=550, internal_vlan_tag=551,
                             status='active', is_active=True)
        db.session.add(self.game); db.session.commit()
        self.team = KothTeam(game_id=self.game.id, student_group_id=sg.id,
                             color='red', submission_token='tok-3.2',
                             display_name='Team A')
        db.session.add(self.team); db.session.commit()

    def tearDown(self):
        db.session.remove(); db.drop_all(); self.ctx.pop()

    def _login(self, user):
        with self.client.session_transaction() as s:
            s['user_id'] = user.id
            s['session_version'] = user.session_version

    def test_state_returns_game(self):
        self._login(self.student)
        r = self.client.get('/koth/api/state')
        self.assertEqual(r.status_code, 200)
        body = r.get_json()
        self.assertEqual(body['game']['id'], self.game.id)
        self.assertIn('scores', body)

    def test_state_redacts_when_scoreboard_hidden(self):
        self.game.show_scoreboard = False
        db.session.commit()
        self._login(self.student)
        r = self.client.get('/koth/api/state')
        body = r.get_json()
        self.assertEqual(body['scores'], {str(self.team.id): 0})
        self.assertTrue(body['hidden']['scoreboard'])

    def test_state_redacts_map_when_hidden(self):
        self.game.show_network_map = False
        db.session.commit()
        self._login(self.student)
        r = self.client.get('/koth/api/state')
        body = r.get_json()
        self.assertEqual(body['boxes'], [])
        self.assertTrue(body['hidden']['network_map'])

    def _arena(self):
        from datetime import datetime, timedelta
        from app.models import KothBox, KothFlag, KothTeam, StudentGroupMember, VMRecord

        other_group = StudentGroup(name='blue-team', display_name='Blue')
        admin = User(login_id='staff', is_admin=True, password_hash='x')
        spectator = User(login_id='spectator', password_hash='x')
        db.session.add_all([other_group, admin, spectator])
        db.session.flush()
        other = KothTeam(game_id=self.game.id, student_group_id=other_group.id,
                         color='blue', submission_token='blue-token', display_name='Blue')
        db.session.add_all([other, StudentGroupMember(
            group_id=other_group.id, user_id=self.outsider.id)])
        box_ids = []
        # Addresses of VLAN 150, an entry VLAN of the default layout
        self.game.entry_vlan_tag = 150
        for vmid, name, ip in [(401, 'own-box', '10.150.0.41'),
                               (402, 'other-box', '10.150.0.42')]:
            vm = VMRecord(vmid=vmid, vm_name=name, vm_type='qemu', node='pve',
                          template_name=f'arena/{name}', student_name='arena',
                          koth_game_id=self.game.id, ip_address=ip,
                          expires_at=datetime.now() + timedelta(hours=1))
            db.session.add(vm)
            db.session.flush()
            box = KothBox(game_id=self.game.id, vm_record_id=vm.id, name=name,
                          ips=[ip], claim_file_path='/claim')
            db.session.add(box)
            db.session.flush()
            box_ids.append(box.id)
        db.session.add_all([
            KothFlag(game_id=self.game.id, name='Own bonus', value='own-flag', points=7),
            KothFlag(game_id=self.game.id, name='Other bonus', value='other-flag', points=29),
        ])
        db.session.commit()
        return admin, spectator, other.id, box_ids

    def _client_for(self, user):
        client = self.app.test_client()
        with client.session_transaction() as s:
            s['user_id'] = user.id
            s['session_version'] = user.session_version
        return client

    def test_hidden_arena_data_is_scoped_in_state_events_and_vm_views(self):
        admin, spectator, other_id, box_ids = self._arena()
        self.game.show_network_map = False
        self.game.show_scoreboard = False
        db.session.commit()
        game_id, team_id = self.game.id, self.team.id
        red, blue, staff, visitor = map(
            self._client_for, (self.student, self.outsider, admin, spectator))

        with patch.object(koth_scorer, 'event_bus', EventBus()), \
                patch.object(koth_scorer, '_read_claim_files', return_value={
                    box_ids[0]: 'tok-3.2', box_ids[1]: 'blue-token',
                }):
            streams = [self._open_stream(koth_scorer.event_bus, client)
                       for client in (red, visitor, staff)]
            try:
                for client, value in ((red, 'own-flag'), (blue, 'other-flag')):
                    bonus = client.post('/koth/api/flags/submit', json={'value': value})
                    self.assertTrue(bonus.json['accepted'])
                koth_scorer.run_tick(game_id)
                views = []
                for stream in streams:
                    frames = []
                    for frame in stream.response:
                        frames.append(frame)
                        if frame.startswith(b'event: scan'):
                            break
                    views.append(b''.join(frames))
            finally:
                for stream in streams:
                    stream.close()

        red_frames, visitor_frames, staff_frames = views
        self.assertIn(b'own-box', red_frames)
        self.assertIn(b'Own bonus', red_frames)
        self.assertNotIn(b'other-box', red_frames)
        self.assertNotIn(b'Other bonus', red_frames)
        self.assertNotIn(b'event: claim', visitor_frames)
        self.assertNotIn(b'event: flag', visitor_frames)
        self.assertNotIn(b'10.150.0.42', visitor_frames)
        self.assertIn(b'other-box', staff_frames)
        self.assertIn(b'Other bonus', staff_frames)
        self.assertIn(b'10.150.0.42', staff_frames)

        state = red.get('/koth/api/state').json
        self.assertEqual(set(state['scores']), {str(team_id)})
        self.assertEqual([box['name'] for box in state['boxes']], ['own-box'])
        self.assertEqual(visitor.get('/koth/api/state').json['scores'], {})
        self.assertEqual(visitor.get('/koth/api/state').json['boxes'], [])
        self.assertEqual(set(staff.get('/koth/api/state').json['scores']),
                         {str(team_id), str(other_id)})

        with patch('app.routes.vm_listing.backend_for', side_effect=RuntimeError('offline')):
            self.assertEqual(red.get('/api/vms/401').status_code, 200)
            self.assertEqual(red.get('/api/vms/402').status_code, 404)
            self.assertEqual(visitor.get('/api/vms/402').status_code, 404)
            self.assertEqual(staff.get('/api/vms/402').status_code, 200)
            self.assertEqual(red.get('/api/vms').json['vms'], [])
            self.assertEqual(red.get('/api/labs').json['labs'], [])

    def test_hiding_arena_redacts_already_queued_scan_frames(self):
        admin, spectator, _, _ = self._arena()
        staff, visitor = map(self._client_for, (admin, spectator))
        game_id = self.game.id
        with patch.object(koth_scorer, 'event_bus', EventBus()), \
                patch.object(koth_scorer, '_read_claim_files', return_value={}):
            stream = self._open_stream(koth_scorer.event_bus, visitor)
            try:
                koth_scorer.run_tick(game_id)
                self.assertIn(b'other-box', next(stream.response))
                koth_scorer.run_tick(game_id)
                response = staff.patch(f'/koth/api/games/{game_id}', json={
                    'show_network_map': False, 'show_scoreboard': False,
                })
                self.assertEqual(response.status_code, 200, response.data)
                self.assertNotIn(b'other-box', next(stream.response))
            finally:
                stream.close()

    def test_my_team_returns_token_for_member(self):
        self._login(self.student)
        r = self.client.get('/koth/api/my-team')
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.get_json()['team']['submission_token'], 'tok-3.2')

    def test_my_team_is_empty_for_a_non_member(self):
        self._login(self.outsider)
        r = self.client.get('/koth/api/my-team')
        self.assertEqual((r.status_code, r.get_json()), (200, {'team': None}))

    def test_no_active_game_returns_204(self):
        self.game.status = 'ended'
        self.game.is_active = False
        db.session.commit()
        self._login(self.student)
        r = self.client.get('/koth/api/state')
        self.assertEqual(r.status_code, 204)

    def _count_session_checks(self):
        """Record every SQL statement that reads users.session_version."""
        from sqlalchemy import event
        seen = []

        def before(conn, cursor, statement, params, context, executemany):
            if 'session_version' in statement:
                seen.append(statement)
        event.listen(db.engine, 'before_cursor_execute', before)
        self.addCleanup(event.remove, db.engine, 'before_cursor_execute', before)
        return seen

    def test_stream_does_not_query_the_database_for_every_frame(self):
        # Every open tab wakes on the same publish. One session check per
        # frame is one pooled connection per tab per tick, all at once:
        # at classroom scale that burst is the size of the class.
        bus = EventBus()
        self._login(self.student)
        with patch.object(koth_scorer, 'event_bus', bus):
            response = self.client.get('/koth/api/stream', buffered=False)
            self.assertEqual(next(response.response), b'retry: 5000\nevent: ping\ndata: {}\n\n')
            checks = self._count_session_checks()
            game_id = self.game.id
            for i in range(1, 6):
                koth_scorer.run_tick(game_id)
                frame = next(response.response)
                self.assertIn(f'"scoring_iteration": {i}'.encode(), frame)
            response.close()
        self.assertLessEqual(len(checks), 1, checks)

    # --- how long an open stream outlives the reason it was allowed -------
    # Revalidation runs every STREAM_REVALIDATE_SEC; shortened here so the
    # bound is measurable. SLACK covers scheduling and the test client.
    BOUND = 0.3
    SLACK = 0.7

    def _open_stream(self, bus, client=None):
        response = (client or self.client).get('/koth/api/stream', buffered=False)
        self.assertEqual(next(response.response), b'retry: 5000\nevent: ping\ndata: {}\n\n')
        return response

    def _seconds_until_stream_ends(self, response, limit=20.0):
        """Read until the generator stops; fail on anything but pings."""
        started = time.monotonic()
        for frame in response.response:
            self.assertEqual(frame, b'event: ping\ndata: {}\n\n')
            self.assertLess(time.monotonic() - started, limit)
        return time.monotonic() - started

    def _revoke_and_measure(self, revoke):
        from app.routes import koth_player
        bus = EventBus()
        self._login(self.student)
        with patch.object(koth_scorer, 'event_bus', bus), \
                patch.object(koth_player, 'STREAM_REVALIDATE_SEC', self.BOUND):
            response = self._open_stream(bus)
            revoke()
            # No publish: an idle stream must also notice.
            return self._seconds_until_stream_ends(response)

    def test_open_stream_ends_within_the_bound_after_logout(self):
        logout_client = self.app.test_client()
        with logout_client.session_transaction() as s:
            s['user_id'] = self.student.id
            s['session_version'] = self.student.session_version
        elapsed = self._revoke_and_measure(lambda: logout_client.post('/auth/logout'))
        self.assertLess(elapsed, self.BOUND + self.SLACK)

    def test_open_stream_ends_within_the_bound_after_disabling_the_user(self):
        # Write through UPDATE: the stream view's db.session.remove() runs in
        # the test's app context, which detaches setUp's instances.
        from sqlalchemy import update
        student_id = self.student.id

        def disable():
            db.session.execute(update(User).where(User.id == student_id)
                               .values(disabled=True))
            db.session.commit()
        elapsed = self._revoke_and_measure(disable)
        self.assertLess(elapsed, self.BOUND + self.SLACK)

    def test_open_stream_ends_within_the_bound_after_deleting_the_user(self):
        from sqlalchemy import delete
        from app.models import StudentGroupMember
        student_id = self.student.id

        def remove():
            db.session.execute(delete(StudentGroupMember)
                               .where(StudentGroupMember.user_id == student_id))
            db.session.execute(delete(User).where(User.id == student_id))
            db.session.commit()
        elapsed = self._revoke_and_measure(remove)
        self.assertLess(elapsed, self.BOUND + self.SLACK)

    def test_ending_the_game_closes_streams_before_vm_cleanup_finishes(self):
        # VM teardown is serial Proxmox work and can take minutes for 22
        # boxes. The players' streams must not wait for it.
        import threading
        from sqlalchemy import select
        from app.routes import koth_player
        game_id = self.game.id
        admin = User(login_id='admin-3.2', is_admin=True, password_hash='x')
        db.session.add(admin)
        db.session.commit()
        admin_client = self.app.test_client()
        with admin_client.session_transaction() as s:
            s['user_id'] = admin.id
            s['session_version'] = admin.session_version
        cleanup_running = threading.Event()
        release_cleanup = threading.Event()

        def blocking_cleanup(_game_id):
            cleanup_running.set()
            release_cleanup.wait(10)
            return 0

        bus = EventBus()
        self._login(self.student)
        result = {}
        with patch.object(koth_scorer, 'event_bus', bus), \
                patch.object(koth_player, 'STREAM_KEEPALIVE_SEC', 1), \
                patch('app.routes.koth_admin._destroy_game_vms',
                      side_effect=blocking_cleanup):
            response = self._open_stream(bus)
            ender = threading.Thread(target=lambda: result.update(
                r=admin_client.post(f'/koth/api/games/{game_id}/end')))
            ender.start()
            try:
                self.assertTrue(cleanup_running.wait(5), 'cleanup never started')
                self.assertTrue(next(response.response).startswith(b'event: game_ended'))
                with self.assertRaises(StopIteration):
                    next(response.response)
                db.session.expire_all()
                self.assertFalse(db.session.execute(
                    select(KothGame.is_active).where(KothGame.id == game_id)).scalar())
                self.assertTrue(ender.is_alive(), 'cleanup finished before the check')
            finally:
                release_cleanup.set()
                ender.join(10)
        self.assertEqual(result['r'].status_code, 200, result['r'].data)

    def test_stream_ends_within_the_bound_when_its_game_stops_being_active(self):
        # A path that ends or resets the game without publishing game_ended
        # (force-reset, a direct DB change) must not leave streams open.
        from sqlalchemy import update
        game_id = self.game.id

        def deactivate():
            db.session.execute(update(KothGame).where(KothGame.id == game_id)
                               .values(status='draft', is_active=False))
            db.session.commit()
        elapsed = self._revoke_and_measure(deactivate)
        self.assertLess(elapsed, self.BOUND + self.SLACK)

    def test_waiting_stream_only_joins_a_new_game_at_its_revalidation_phase(self):
        from types import SimpleNamespace
        from app.routes import koth_player

        self.game.is_active = False
        db.session.commit()
        game_id = self.game.id
        self._login(self.student)
        bus = EventBus()
        clock = SimpleNamespace(monotonic=lambda: 0)
        with patch.object(koth_scorer, 'event_bus', bus), \
                patch.object(koth_player, 'time', clock), \
                patch.object(koth_player.random, 'uniform', return_value=30), \
                patch.object(koth_player, 'STREAM_KEEPALIVE_SEC', 0):
            stream = self._open_stream(bus)
            try:
                db.session.get(KothGame, game_id).is_active = True
                db.session.commit()
                koth_scorer.run_tick(game_id)
                self.assertEqual(next(stream.response), b'event: ping\ndata: {}\n\n')
                clock.monotonic = lambda: 30
                koth_scorer.run_tick(game_id)
                self.assertTrue(next(stream.response).startswith(b'event: scan'))
            finally:
                stream.close()

    def test_stream_opened_between_games_follows_the_next_game_and_ends_with_it(self):
        from app.routes import koth_player
        self.game.status = 'ended'
        self.game.is_active = False
        db.session.commit()
        bus = EventBus()
        self._login(self.student)
        with patch.object(koth_scorer, 'event_bus', bus), \
                patch.object(koth_player, 'STREAM_REVALIDATE_SEC', self.BOUND):
            response = self._open_stream(bus)
            # No game: the stream stays open (closing it would only make
            # every tab reconnect every 5 s until a game starts).
            deadline = time.monotonic() + 3 * self.BOUND
            while time.monotonic() < deadline:
                self.assertEqual(next(response.response), b'event: ping\ndata: {}\n\n')
            game2 = KothGame(name='g2', deployment_group_name='x',
                             entry_vlan_tag=552, internal_vlan_tag=553,
                             status='active', is_active=True)
            db.session.add(game2)
            db.session.commit()
            deadline = time.monotonic() + 2 * self.BOUND
            while time.monotonic() < deadline:
                self.assertEqual(next(response.response), b'event: ping\ndata: {}\n\n')
            game2.status = 'ended'
            game2.is_active = False
            db.session.commit()
            elapsed = self._seconds_until_stream_ends(response)
        self.assertLess(elapsed, self.BOUND + self.SLACK)
