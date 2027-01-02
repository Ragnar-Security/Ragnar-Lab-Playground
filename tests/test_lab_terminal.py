"""The text of a lab's terminal: what stands in it, who reads which lines, and that
it only ever grows."""

import copy
import json
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest

from app import coordination, lab_job_view, lab_jobs, lab_terminal
from app.lab_jobs import Ended
from app.models import (
    LabTerminal, LabTerminalHide, LabTerminalLine, StudentGroupMember, StudentLabAssignment,
    VMRecord, db)
from app.routes import vm_lifecycle
from tests.lab_api import TERMINAL, case, cases, check
from tests.lab_portal import LONG_LOGIN, portal, recorded  # noqa: F401

LABS = {name: example['lab'] for name, example in cases('labs').items()}
DEPLOYMENT = 'dca758fd47f2bcd3bbf3f20bbfe2e975'
PIVOT = ('attacker', 'web01', 'files')
START = datetime(2027, 1, 1, 10, 0)
MODULES = (lab_jobs, lab_terminal, lab_job_view, vm_lifecycle)


class Clock:
    """All clocks that the text depends on. `now` is in seconds since START."""

    def __init__(self, monkeypatch):
        self.now = 0.0
        clock = self

        class Datetime(datetime):
            @classmethod
            def now(cls, tz=None):
                return START + timedelta(seconds=clock.now)
        for module in MODULES:
            monkeypatch.setattr(module, 'datetime', Datetime)
        monkeypatch.setattr(lab_jobs, 'time', SimpleNamespace(
            monotonic=lambda: self.now, sleep=lambda _seconds: None))
        monkeypatch.setattr(coordination, 'database_clock', lambda _conn: self.now)


class Reader:
    """Somebody whose page never forgets a line: fails when one that was read has
    changed, has moved or is gone."""

    def __init__(self, portal, login, scope='mine'):  # noqa: F811
        self.portal, self.login, self.scope = portal, login, scope
        self.read = {}

    def boxes(self):
        self.portal.write()
        path = f'/api/jobs?scope={self.scope}'
        boxes = self.portal.get(self.login, path)['terminals']
        check(boxes, [TERMINAL])
        for box in boxes:
            before = self.read.get(box['id'], [])
            assert box['lines'][:len(before)] == before
            assert [line['n'] for line in box['lines']] == list(range(1, len(box['lines']) + 1))
        # A page that asks for what is new has the same text.
        after = ''.join(f"&after={box['id']}:{len(self.read.get(box['id'], []))}" for box in boxes)
        for box, new in zip(boxes, self.portal.get(self.login, path + after)['terminals']):
            assert {**new, 'lines': self.read.get(box['id'], []) + new['lines']} == box
            self.read[box['id']] = box['lines']
        return boxes

    def box(self, lab=None):
        [box] = [box for box in self.boxes() if lab in (None, box['lab'])]
        return box

    def text(self, lab=None):
        return [(line['kind'], line['text']) for line in self.box(lab)['lines']]


class World:
    def __init__(self, portal, monkeypatch):  # noqa: F811
        self.portal, self.monkeypatch, self.clock = portal, monkeypatch, Clock(monkeypatch)
        self.seen = []
        self.reader = None

    def watch(self, login='student', scope='mine'):
        self.reader = Reader(self.portal, login, scope)

    def look(self):
        box = self.reader.box()
        if not self.seen or len(box['lines']) > len(self.seen[-1]['lines']):
            self.seen.append(box)

    def at(self, seconds):
        self.clock.now = float(seconds)

    def add_lab(self, example, *, launch=None, until, **options):
        lab = {**LABS[example], 'launch': launch or LABS[example]['launch']}
        if options.pop('without_addresses', False):
            lab = copy.deepcopy(lab)
            for host in lab['hosts']:
                host['address'] = None
        return self.portal.add_lab(lab, expires_at=START + timedelta(seconds=until), **options)

    def launch(self, lab, steps, **options):
        """`steps`: a function that gets the progress and does what a launch does."""
        return self.portal.launch(lab, steps, **options)

    def created(self, names, ends, *, done, lab, until, at=0.0, looks=(), **options):
        """The steps of a launch that works, one machine after the other."""
        def work(progress):
            self.at(at + 0.4)
            progress.begin('reserve')
            self.at(at + 1.2)
            progress.done('reserve')
            progress.deployment(LABS[lab]['launch'], 'proxmox')
            for name in names:
                progress.begin('create', name)
            self.at(at + 3)
            if 'created' in looks:
                self.look()
            for name, end in sorted(zip(names, ends), key=lambda pair: pair[1]):
                self.at(at + end)
                progress.done('create', name)
                if name in looks:
                    self.look()
            self.at(at + done - 0.5)
            progress.begin('record')
            self.at(at + done)
            self.add_lab(lab, until=until, **options)
            return recorded(progress)
        return work

    def destroy(self, example, ends, *, at, starter='student', looks=()):
        """As a job that deletes the machines one after the other."""
        with self.portal.app.app_context():
            numbers = [record.id for record in VMRecord.query.filter_by(
                deployment_id=LABS[example]['launch']).order_by(VMRecord.id)]

        def work(progress):
            for number, end in zip(numbers, ends):
                progress.begin('delete', str(number))
                self.at(self.clock.now + 1.5)
                if number in looks:
                    self.look()
                self.at(at + end)
                self.portal.remove(number)
                progress.done('delete', str(number))
            return Ended('done')
        self.at(at)
        return self.portal.destroy(numbers, work, starter=starter)

    def extend(self, example, *, at, login='student'):
        self.at(at)
        answer = self.portal.client(login).post('/extend', data={
            'launch': LABS[example]['launch']})
        assert answer.get_json()['success'] is True, answer.get_json()


@pytest.fixture
def world(portal, monkeypatch):  # noqa: F811
    return World(portal, monkeypatch)


# ---- The examples ------------------------------------------------------------

def _pivot(world, *, at=0.0, looks=(), **options):
    world.at(at)
    world.launch('Pivot Lab', world.created(
        PIVOT, (58, 61, 96), done=97, lab='up', until=at + 97 + 4 * 3600, at=at, looks=looks,
        **options))


def story(world):
    world.watch()
    _pivot(world, looks=('created', 'web01'))
    world.look()
    world.at(131)
    # The last machine has no address yet.
    world.portal.proxmox.guests[9003]['ips'] = []
    world.portal.get('student', '/api/labs')
    world.look()
    world.portal.proxmox.guests[9003]['ips'] = ['10.201.4.11']
    _forget_addresses()
    world.at(146)
    world.portal.get('student', '/api/labs')
    world.look()
    world.extend('up', at=3 * 3600 + 12 * 60 + 5)
    world.look()
    world.destroy('up', (13, 31, 43), at=9 * 3600 + 40 * 60 + 30, looks=(1, 2))
    world.look()


def time_is_up(world):
    world.watch()
    world.launch('Windows Desktop', world.created(
        ('desktop',), (74,), done=75, lab='ends_soon', until=75 + 2 * 3600))
    world.look()
    world.at(75 + 2 * 3600 + 16)
    world.portal.remove(1)
    world.portal.run(world.portal.jobs.settle)
    world.look()


def removed_by_staff(world):
    world.watch()
    _pivot(world)
    world.look()
    world.destroy('up', (13, 31, 43), at=1800, starter='staff')
    world.look()


def failed(world):
    world.watch()

    def work(progress):
        world.at(0.4)
        progress.begin('reserve')
        world.at(1.2)
        progress.done('reserve')
        progress.deployment(DEPLOYMENT, 'proxmox')
        for name in PIVOT:
            progress.begin('create', name)
        world.at(58)
        progress.done('create', 'attacker')
        world.look()
        world.at(87)
        progress.fail('create', 'web01', 'unreachable')
        progress.cleanup()
        world.at(89)
        world.look()
        world.at(118)
        progress.done('cleanup')
        return Ended('failed', 'unreachable')
    world.launch('Pivot Lab', work)
    world.look()


def settled_later(world):
    world.watch()
    portal = world.portal  # noqa: F811

    class Killed(BaseException):
        """The process ends here."""

    def work(progress):
        world.at(0.4)
        progress.begin('reserve')
        world.at(1.2)
        progress.done('reserve')
        progress.deployment(DEPLOYMENT, 'proxmox')
        for name in PIVOT:
            progress.begin('create', name)
        world.at(3)
        progress.write()
        world.look()
        portal.claim(DEPLOYMENT, 9101, 9102)
        raise Killed()
    with world.monkeypatch.context() as patch:
        patch.setattr(lab_jobs.Progress, 'close', lambda progress, ended: None)
        patch.setattr(lab_jobs.LabJobs, '_store_end_of', lambda jobs, progress: None)
        with pytest.raises(Killed):
            world.launch('Pivot Lab', work)
    portal.restart(world.monkeypatch)
    world.at(48)
    portal.run(portal.jobs.take_over)
    world.look()
    portal.settle_claims(DEPLOYMENT)
    world.at(1420)
    portal.run(portal.jobs.settle)
    world.look()


def _team(world, **options):
    world.launch('Team Lab', world.created(
        ('gateway', 'srv01'), (66, 52), done=67, lab='group_through', until=67 + 8 * 3600,
        owner='team-1', without_addresses=True, **options), starter='student02', group='team-1')


def launched_by_a_mate(world):
    world.watch()
    _team(world, looks=('created',))
    world.look()
    world.extend('group_through', at=7 * 3600 + 20 * 60)
    world.look()


def ended_for_a_mate(world):
    world.watch()
    _team(world)
    world.destroy('group_through', (9, 17), at=3600, starter='student02')
    world.look()


def destroyed_at_the_second_try(world):
    world.watch()
    numbers = world.add_lab('cloud_two_networks', until=3600)

    def unanswered(progress):
        progress.begin('delete', '1')
        world.at(2)
        world.look()
        world.at(50)
        progress.fail('delete', '1', 'unreachable')
        return Ended('unconfirmed', 'unreachable')
    world.portal.destroy(numbers, unanswered)
    world.look()

    def work(progress):
        for number, end in zip(numbers, (369, 378)):
            progress.begin('delete', str(number))
            world.at(end)
            world.portal.remove(number)
            progress.done('delete', str(number))
        progress.begin('release')
        world.at(380)
        progress.done('release', reason='later')
        return Ended('done')
    world.at(360)
    world.portal.destroy(numbers, work)
    world.look()


def hostile_name(world):
    world.watch()

    def work(progress):
        world.at(0.4)
        progress.begin('reserve')
        world.at(0.8)
        return Ended('failed', 'no_place')
    world.launch(LABS['hostile_name']['name'], work)
    world.look()


def staff_logins(world):
    world.watch('staff')
    world.launch('Staff Demo', world.created(
        ('demo',), (33,), done=35, lab='launched_by_staff', until=35 + 6 * 3600, owner='team-1',
        without_addresses=True,
        created_by_user_id=world.portal.run(lambda: world.portal.user_id('staff'))),
        starter='staff', group='team-1', staff_only=True)
    world.look()
    world.extend('launched_by_staff', at=5 * 3600 + 1800, login='staff02')
    world.look()


def bulk(world):
    world.watch('staff')
    numbers = [world.add_lab(name, until=9 * 3600, owner=owner, first_id=first)[0]
               for name, owner, first in (('masked', 'student02', 1), ('up', 'student03', 11),
                                          ('ends_soon', LONG_LOGIN, 21))]

    def work(progress):
        for number, end in zip(numbers, (8, 26, 40)):
            progress.begin('delete', str(number))
            world.at(world.clock.now + 2)
            world.look()
            world.at(end)
            world.portal.remove(number)
            progress.done('delete', str(number))
        return Ended('done')
    world.portal.destroy(numbers, work, starter='staff', is_bulk=True)
    world.look()


STORIES = {story.__name__: story for story in (
    story, time_is_up, removed_by_staff, failed, settled_later, launched_by_a_mate,
    ended_for_a_mate, destroyed_at_the_second_try, hostile_name, staff_logins, bulk)}


def _forget_addresses():
    from app.routes import utils
    with utils._IP_CACHE_LOCK:
        utils._IP_CACHE.clear()


def _without_zone(box, example=None):
    """The example was made in another time zone, and ids are random."""
    def plain(value):
        return value and datetime.fromisoformat(value).replace(tzinfo=None).isoformat()
    return {**box, **({key: example[key] for key in ('id', 'launch')} if example else {}),
            'lines': [{**line, 'at': plain(line['at']), 'until': plain(line['until'])}
                      for line in box['lines']]}


def test_every_example_has_its_story():
    assert set(STORIES) == set(cases('terminals'))


@pytest.mark.parametrize('name', STORIES)
def test_a_terminal_reads_like_its_example(world, name):
    example = case('terminals', name)
    STORIES[name](world)
    assert (world.reader.login, world.reader.scope) == (example['viewer'], example['scope'])
    assert len(world.seen) == len(example['snapshots'])
    for box, snapshot in zip(world.seen, example['snapshots']):
        assert (box['launch'] is None) is (snapshot['launch'] is None)
        assert _without_zone(box, snapshot) == _without_zone(snapshot)
    assert len({box['id'] for box in world.seen}) == 1


# ---- Who reads what ----------------------------------------------------------

def _works(progress):
    progress.begin('reserve')
    progress.done('reserve')
    return recorded(progress)


def _fails(progress):
    return Ended('failed', 'no_place')


def _boxes(portal, login, scope='mine'):  # noqa: F811
    portal.write()
    return {box['lab']: box for box in portal.get(login, f'/api/jobs?scope={scope}')['terminals']}


def test_only_staff_read_the_logins_of_others(world):
    world.watch('staff02', 'all')
    _team(world)
    names = {login: _boxes(world.portal, login, scope)['Team Lab']['lines'][0]['who']
             for login, scope in (('student02', 'mine'), ('student', 'mine'), ('staff', 'all'))}
    assert names == {'student02': 'student02', 'student': None, 'staff': 'student02'}


def test_who_has_a_box(world, portal):  # noqa: F811
    portal.launch('Pivot Lab', _fails)
    portal.launch('Team Lab', _fails, group='team-1')
    portal.launch('Staff Demo', _fails, starter='staff', group='team-1', staff_only=True)
    assert set(_boxes(portal, 'student')) == {'Pivot Lab', 'Team Lab'}
    assert set(_boxes(portal, 'student02')) == {'Team Lab'}
    assert _boxes(portal, 'student03') == _boxes(portal, 'student04') == {}
    assert set(_boxes(portal, 'staff')) == {'Staff Demo'}
    assert set(_boxes(portal, 'staff', 'all')) == {'Pivot Lab', 'Team Lab', 'Staff Demo'}
    with portal.app.app_context():
        # The lab is hidden from the other member, who must not learn of the try.
        db.session.add(StudentLabAssignment(
            user_id=portal.user_id('student'), deployment_group_name='Team Lab'))
        db.session.commit()
    assert _boxes(portal, 'student02') == {} and 'Team Lab' in _boxes(portal, 'student')
    with portal.app.app_context():
        StudentGroupMember.query.delete()
        db.session.commit()
    assert set(_boxes(portal, 'student')) == {'Pivot Lab'}


# Catches staff whose destroy is told to the owner step by step, and a box that
# appears only because of it.
@pytest.mark.parametrize('is_known', [True, False])
def test_what_staff_do_to_the_lab_of_a_person(world, is_known):
    portal = world.portal  # noqa: F811
    if is_known:
        _pivot(world)
    else:
        world.add_lab('up', until=3600)
    world.at(200)
    seen = []

    def work(progress):
        progress.begin('delete', '1')
        world.at(210)
        seen.append(_boxes(portal, 'student'))
        # Nor does the time that an address comes after something nobody knows of.
        portal.get('student', '/api/labs')
        progress.fail('delete', '1', 'not_ours')
        return Ended('failed', 'not_ours')
    numbers = portal.run(lambda: [record.id for record in VMRecord.query])
    portal.destroy(numbers, work, starter='staff')
    _forget_addresses()
    world.at(300)
    portal.get('student', '/api/labs')
    for boxes in (*seen, _boxes(portal, 'student')):
        assert 'destroy' not in json.dumps(boxes) and 'delete' not in json.dumps(boxes)
        assert bool(boxes) is is_known
    if is_known:
        last = _boxes(portal, 'student')['Pivot Lab']['lines'][-1]
        assert (last['text'], last['seconds']) == ('files has 10.201.4.11', 300)
    texts = [line['text'] for line in _boxes(portal, 'staff')['Pivot Lab']['lines']]
    assert 'destroy Pivot Lab' in texts and 'delete attacker' in texts


def test_a_hidden_address_is_told_as_the_list_has_it(world):
    portal = world.portal  # noqa: F811
    _works_and_runs = world.created(('dc01', 'srv01', 'attacker'), (5, 6, 7), done=9, lab='masked',
                                    until=3600)
    portal.launch('Small Domain', _works_and_runs)
    # Whoever asks first, each reads their own version.
    portal.get('staff', '/api/labs?scope=all')
    told = {login: json.dumps(_boxes(portal, login, scope)) for login, scope in (
        ('student', 'mine'), ('staff', 'all'))}
    assert '10.201.4.xxx' in told['student'] and '10.201.4.77' not in told['student']
    assert '10.201.4.77' in told['staff'] and 'xxx' not in told['staff']


# ---- Which box ---------------------------------------------------------------

def test_a_launch_that_finds_its_lab_writes_into_the_box_of_it(world):
    world.watch()
    _pivot(world)
    world.at(500)
    job_id = world.portal.launch('Pivot Lab', lambda _progress: Ended('done', launch=DEPLOYMENT))
    box = world.reader.box()
    assert [line['text'] for line in box['lines'][-3:]] == [
        'launch Pivot Lab', 'checked the lab', 'Pivot Lab runs']
    assert box['lines'][-1]['until'] is not None and not box['ended']
    assert world.portal.seen('student', job_id)['terminal'] == box['id']
    [lab] = world.portal.get('student', '/api/labs')['labs']
    assert lab['terminal'] == box['id']


# A launch that removes what is left of its lab first is about the same lab.
def test_a_launch_over_its_own_rest_goes_on_in_the_same_box(world):
    world.watch()
    _pivot(world)
    before = world.reader.box()

    def work(progress):
        progress.extra('clear')
        world.portal.remove(1, 2, 3)
        world.portal.run(world.portal.jobs.settle)
        progress.done('clear')
        progress.deployment('e' * 32, 'proxmox')
        world.add_lab('up', launch='e' * 32, until=7200)
        return recorded(progress)
    world.at(500)
    world.portal.launch('Pivot Lab', work)
    box = world.reader.box()
    assert (box['id'], box['launch'], box['ended']) == (before['id'], 'e' * 32, False)
    assert not [line for line in box['lines'] if line['kind'] == 'note']


def test_a_box_stays_for_a_day_or_until_the_next_launch(world):
    portal = world.portal  # noqa: F811
    portal.launch('Pivot Lab', _fails)
    world.at(23.9 * 3600)
    assert set(_boxes(portal, 'student')) == {'Pivot Lab'}
    world.at(24.1 * 3600)
    assert _boxes(portal, 'student') == {}
    portal.launch('Pivot Lab', _fails)
    world.at(25 * 3600)
    # The launch of a group is another owner's.
    portal.launch('Team Lab', _fails, group='team-1')
    assert set(_boxes(portal, 'student')) == {'Pivot Lab', 'Team Lab'}
    portal.launch('Windows Desktop', _fails)
    assert set(_boxes(portal, 'student')) == {'Windows Desktop', 'Team Lab'}


# The order in which they began, whatever happens with them.
def test_the_newest_box_comes_first(world):
    portal = world.portal  # noqa: F811
    _team(world)
    world.at(1000)
    _pivot(world, at=1000)

    def order():
        return [box['lab'] for box in portal.get('student', '/api/jobs')['terminals']]
    assert order() == ['Pivot Lab', 'Team Lab']
    world.extend('group_through', at=7.5 * 3600)
    assert order() == ['Pivot Lab', 'Team Lab']


# Catches text that goes with its job, and boxes that are kept for ever.
def test_the_text_lives_as_long_as_the_lab(world):
    portal = world.portal  # noqa: F811
    world.watch()
    _pivot(world)
    world.reader.boxes()
    portal.launch('Pivot Lab', _fails, starter='student03')
    world.at(31 * 86400)
    assert portal.run(lab_jobs.forget_old) == 2
    assert len(world.reader.text('Pivot Lab')) == 11
    assert portal.run(lambda: LabTerminal.query.count()) == 1
    assert portal.run(lambda: {line.terminal_id for line in LabTerminalLine.query}) == {
        world.reader.box()['id']}


# ---- Hiding ------------------------------------------------------------------

def test_hiding_a_box(world):
    portal = world.portal  # noqa: F811
    portal.launch('Team Lab', _fails, group='team-1')
    box_id = _boxes(portal, 'student')['Team Lab']['id']

    def hide(login, terminal_id=box_id):
        return portal.client(login).post(f'/api/terminals/{terminal_id}/hide')
    gone = case('refusals', 'terminal_gone')
    for login, terminal_id in (('student03', box_id), ('student', 'unknown')):
        answer = hide(login, terminal_id)
        assert (answer.status_code, answer.get_json()) == (gone['status'], gone['answer'])
    assert hide('student').get_json() == case('answers', 'hidden')['answer']
    assert hide('student').status_code == 404
    # For this person only, and its job with it.
    assert portal.get('student', '/api/jobs') == {'success': True, 'jobs': [], 'terminals': []}
    assert set(_boxes(portal, 'student02')) == {'Team Lab'}
    assert hide('staff').status_code == 200 and _boxes(portal, 'staff', 'all') == {}
    assert portal.run(lambda: LabTerminalHide.query.count()) == 2


def test_a_lab_that_runs_cannot_be_hidden(world):
    portal = world.portal  # noqa: F811
    seen = []

    def work(progress):
        seen.append(portal.client('student').post(f'/api/terminals/{progress.job_id}/hide'))
        return _works(progress)
    portal.launch('Team Lab', work, group='team-1')
    _pivot(world)
    numbers = portal.run(lambda: [record.id for record in VMRecord.query])

    def destroy(progress):
        for number in numbers:
            progress.fail('delete', str(number), 'not_ours')
        return Ended('failed', 'not_ours')
    portal.destroy(numbers, destroy)
    box = _boxes(portal, 'student')['Pivot Lab']
    assert box['lines'][-1]['kind'] == 'fail' and not box['ended'] and not box['can_hide']
    seen.append(portal.client('student').post(f"/api/terminals/{box['id']}/hide"))
    assert [answer.status_code for answer in seen] == [404, 404]


# ---- When lines are written --------------------------------------------------

def test_a_step_is_told_when_it_has_taken_a_second(world):
    portal, texts = world.portal, []  # noqa: F811

    def work(progress):
        progress.begin('reserve')
        for seconds in (0.9, 1.1):
            world.at(seconds)
            # Nothing has changed since; the writer comes back by itself.
            texts.append(list(_boxes(portal, 'student')['Pivot Lab']['lines']))
        return _works(progress)
    portal.launch('Pivot Lab', work)
    assert [line['text'] for line in texts[1][len(texts[0]):]] == ['reserve a place for 3 machines']


# Catches a text that depends on when it was written: after an outage of the
# database it is the same as without one.
def test_an_outage_of_the_database_leaves_no_trace_in_the_text(world, monkeypatch):
    portal, texts = world.portal, []  # noqa: F811
    for is_away in (False, True):
        world.at(0)

        def work(progress, is_away=is_away):
            with monkeypatch.context() as patch:
                if is_away:
                    patch.setattr(portal, 'write', lambda: None)
                world.at(0.5)
                progress.begin('reserve')
                world.at(2)
                portal.write()
                progress.done('reserve')
                progress.begin('create', 'attacker')
                progress.begin('create', 'web01')
                for seconds, name in ((2.4, 'attacker'), (3.5, None), (9, 'web01')):
                    world.at(seconds)
                    if name:
                        progress.done('create', name)
                    portal.write()
            return recorded(progress)
        portal.launch('Pivot Lab', work, starter='student03' if is_away else 'student')
        texts.append([(line['kind'], line['seconds'], line['text']) for line in _boxes(
            portal, 'student03' if is_away else 'student')['Pivot Lab']['lines']])
    assert texts[0] == texts[1] and ('begin', 2, 'create web01 and start it') in texts[0]
    assert ('begin', 2, 'create attacker and start it') not in texts[0]


def test_an_address_is_told_once_and_never_inside_a_job(world):
    portal = world.portal  # noqa: F811
    world.watch()

    def work(progress):
        world.add_lab('up', until=7200)
        progress.deployment(DEPLOYMENT, 'proxmox')
        recorded(progress)
        portal.get('student', '/api/labs')
        return Ended('done')
    portal.launch('Pivot Lab', work)
    assert world.reader.text()[-1] == ('ok', 'Pivot Lab runs')
    for _ in range(2):
        portal.get('student', '/api/labs')
    addresses = ['attacker has 10.101.4.12', 'web01 has 10.101.4.13', 'files has 10.201.4.11']
    assert [text for _kind, text in world.reader.text()[-4:]] == ['Pivot Lab runs', *addresses]
    portal.proxmox.guests[9002]['ips'] = ['10.101.4.99']
    _forget_addresses()
    portal.get('student', '/api/labs')
    assert [text for _kind, text in world.reader.text()[-2:]] == [
        addresses[-1], 'web01 has 10.101.4.99']


def test_a_list_of_labs_does_not_need_the_terminal(world, monkeypatch):
    _pivot(world)

    def fail(*_about, **_more):
        raise RuntimeError('the database is away')
    monkeypatch.setattr(lab_terminal, '_tell_addresses_of', fail)
    [lab] = world.portal.get('student', '/api/labs')['labs']
    assert lab['hosts'][0]['address'] == '10.101.4.12'


# The line and the new end time are one commit.
def test_an_extension_that_cannot_be_told_did_not_happen(world, monkeypatch):
    portal = world.portal  # noqa: F811
    _pivot(world)
    world.at(3.5 * 3600)

    def ends():
        return portal.run(lambda: {record.expires_at for record in VMRecord.query})
    before, lines = ends(), _boxes(portal, 'student')['Pivot Lab']['lines']
    with monkeypatch.context() as patch:
        patch.setattr(db.session, 'commit', lambda: (_ for _ in ()).throw(RuntimeError('away')))
        answer = portal.client('student').post('/extend', data={'launch': DEPLOYMENT})
    assert answer.get_json()['success'] is False and ends() == before
    assert _boxes(portal, 'student')['Pivot Lab']['lines'] == lines


@pytest.mark.parametrize('chosen', ['all', 'one'])
def test_staff_who_extend_many_machines(world, chosen):
    portal = world.portal  # noqa: F811
    world.watch()
    _pivot(world)
    before = world.reader.text()
    machines = portal.run(lambda: [
        {'id': record.id, 'vmid': record.vmid, 'launch': record.deployment_id}
        for record in VMRecord.query])
    answer = portal.client('staff').post('/admin/bulk-extend', json={
        'machines': machines if chosen == 'all' else machines[:1], 'minutes': 90})
    assert answer.get_json()['success'] is True
    # A lab ends with the first of its machines.
    assert world.reader.text()[len(before):] == ([
        ('prompt', 'extend Pivot Lab'), ('ok', 'extended by 90 minutes, runs')]
        if chosen == 'all' else [])


@pytest.mark.parametrize('minutes, text', [
    (1, '1 minute'), (60, '1 hour'), (90, '90 minutes'), (1440, '24 hours')])
def test_how_long_an_extension_is(minutes, text):
    assert lab_terminal._duration(minutes) == text


def test_a_lab_from_before_has_its_box_with_the_first_thing_done(world):
    portal = world.portal  # noqa: F811
    world.watch()
    world.add_lab('up', until=1800, created_at=START - timedelta(days=2))
    [lab] = portal.get('student', '/api/labs')['labs']
    assert portal.get('student', '/api/jobs')['terminals'] == []
    world.extend('up', at=5)
    assert world.reader.box()['id'] == lab['terminal'] == lab['launch']
    world.destroy('up', (13, 31, 43), at=100)
    assert world.reader.text()[0] == ('prompt', 'extend Pivot Lab')
    assert world.reader.text()[-1] == ('ok', 'Pivot Lab is gone')


@pytest.mark.parametrize('value, positions', [
    ('abc:3', {'abc': 3}), ('abc:', {}), ('abc', {}), (':', {}), ('a:b:12', {'a:b': 12}),
    ('abc:-1', {}), ('abc:²', {}), ('abc:' + '9' * 99, {'abc': 999999999})])
def test_what_a_page_says_it_has(value, positions):
    assert lab_terminal.read_positions([value]) == positions


def test_every_step_has_words_for_its_end():
    assert set(lab_terminal.DONE_STEPS) == set(lab_job_view.STEPS)
