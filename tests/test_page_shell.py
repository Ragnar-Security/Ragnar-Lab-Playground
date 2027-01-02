"""The frame of every page: who may open it, where signing in leads, and what
the navigation and the status bar say."""

import re
from datetime import datetime, timedelta
from pathlib import Path

import pytest
from jinja2 import UndefinedError

from app.models import KothGame, StudentGroup, StudentGroupMember, User, VMRecord, db
from app.routes.vm_creation import FAILED_DEPLOY_MARKER
from tests.js_views import render_view

EVERYONES_PAGES = ('/launch', '/labs', '/vpn')
STAFF_PAGES = ('/all-labs', '/people', '/groups', '/lab-access', '/settings')
HOSTILE = '<img src=x onerror="alert(1)">'
TEMPLATES = Path(__file__).resolve().parent.parent / 'templates'


def _user(login, is_admin=False):
    # Nobody signs in with a password here, and hashing one is slow.
    user = User(login_id=login, is_admin=is_admin, session_version=1, password_hash='unused')
    db.session.add(user)
    db.session.commit()
    return user.id


def _signed_in(app, login='student01', is_admin=False):
    with app.app_context():
        user_id = _user(login, is_admin)
    client = app.test_client()
    with client.session_transaction() as session:
        session['user_id'] = user_id
        session['session_version'] = 1
    return client


@pytest.fixture
def student(app):
    return _signed_in(app)


@pytest.fixture
def staff(app):
    return _signed_in(app, 'staff01', is_admin=True)


def _tabs(html):
    """(key, label, is current) of each tab, in order."""
    return [(key, label.strip(), 'aria-current="page"' in attributes)
            for attributes, key, label in re.findall(
                r'<a class="tab"([^>]*)>\s*<span[^>]*>(\d)</span>([^<]+)</a>', html)]


# ---- Who may open which page -------------------------------------------------

@pytest.mark.parametrize('path', EVERYONES_PAGES + STAFF_PAGES)
def test_signed_out_people_sign_in_first_and_come_back(app, client, path):
    answer = client.get(path)
    assert answer.status_code == 302
    form = answer.headers['Location']
    assert form == f'/?next={path}'
    assert client.get(form).status_code == 200

    # The form opens its own address again once the person is signed in.
    back = _signed_in(app, is_admin=True).get(form)
    assert (back.status_code, back.headers['Location']) == (302, path)


@pytest.mark.parametrize('path', STAFF_PAGES)
def test_staff_pages_refuse_students(student, path):
    answer = student.get(path)
    assert answer.status_code == 403
    assert 'Your account cannot open this page.' in answer.get_data(as_text=True)


@pytest.mark.parametrize('path', EVERYONES_PAGES + STAFF_PAGES)
def test_each_page_opens_and_marks_its_own_tab(staff, path):
    answer = staff.get(path)
    assert answer.status_code == 200
    current = [label for _, label, is_current in _tabs(answer.get_data(as_text=True)) if is_current]
    assert current == [{'/labs': 'my labs', '/all-labs': 'all labs', '/lab-access': 'lab access'}.get(path, path[1:])]


# ---- Where signing in leads --------------------------------------------------

# Catches an open redirect: a link to the portal that ends on another site, or
# that does something instead of showing something.
@pytest.mark.parametrize('target', [
    '//evil.example', 'https://evil.example', '/\\evil.example', '/launch@evil.example',
    '/launch/../auth/logout', '/auth/logout', 'launch', '/launch?next=//evil.example',
    'javascript:alert(1)', '/', '',
])
def test_unknown_targets_are_ignored(student, target):
    answer = student.get('/', query_string={'next': target})
    assert (answer.status_code, answer.headers['Location']) == (302, '/launch')


def test_the_game_pages_are_valid_targets(staff):
    for path in ('/koth', '/admin/koth'):
        assert staff.get('/', query_string={'next': path}).headers['Location'] == path


def test_signed_in_people_have_no_use_for_the_forms(client, student):
    for path, form in (('/', 'signin-form'), ('/register', 'register-form')):
        assert f'id="{form}"' in client.get(path).get_data(as_text=True)
        answer = student.get(path)
        assert (answer.status_code, answer.headers['Location']) == (302, '/launch')


# ---- What a browser may keep ---------------------------------------------------

# Catches staff pages that a browser shows again after somebody has lost the
# role or signed out.
@pytest.mark.parametrize('path', ['/', '/launch', '/all-labs', '/koth', '/?next=/labs'])
def test_pages_of_signed_in_people_are_not_stored(staff, student, path):
    for client in (staff, student):  # the student gets the error page for /all-labs
        assert client.get(path).headers['Cache-Control'] == 'private, no-store'


# The answers for the pages: the flags and team tokens of a game are among them.
@pytest.mark.parametrize('path', [
    '/koth/api/games/current', '/koth/api/my-team', '/koth/api/state', '/templates', '/api/vms',
    '/admin/students', '/no/such/address'])
def test_answers_for_signed_in_people_are_not_stored(staff, student, path):
    for client in (staff, student):
        assert client.get(path).headers['Cache-Control'] == 'private, no-store'


def test_files_and_the_sign_in_form_may_be_stored(client, staff):
    assert 'no-store' not in client.get('/').headers.get('Cache-Control', '')
    assert 'no-store' not in staff.get('/static/css/tokens.css').headers.get('Cache-Control', '')


def test_losing_the_role_takes_effect_at_once(app, staff):
    assert staff.get('/all-labs').status_code == 200
    with app.app_context():
        User.query.one().is_admin = False
        db.session.commit()
    assert staff.get('/all-labs').status_code == 403
    assert '/all-labs' not in staff.get('/launch').get_data(as_text=True)


# ---- Navigation --------------------------------------------------------------

# Catches staff pages that are only hidden by the style sheet.
def test_students_get_no_trace_of_staff_pages(student):
    html = student.get('/launch').get_data(as_text=True)
    assert [label for _, label, _ in _tabs(html)] == ['launch', 'my labs', 'vpn', 'koth']
    for path in STAFF_PAGES:
        assert path not in html and path[1:] not in re.sub(r'<[^>]+>', ' ', html)
    assert 'staff' not in html.lower()


def test_staff_get_all_pages(staff):
    html = staff.get('/launch').get_data(as_text=True)
    assert [(key, label) for key, label, _ in _tabs(html)] == [
        ('1', 'launch'), ('2', 'my labs'), ('3', 'vpn'), ('4', 'koth'), ('5', 'all labs'),
        ('6', 'people'), ('7', 'groups'), ('8', 'lab access'), ('9', 'settings')]


def test_without_a_vpn_the_page_is_gone_and_the_keys_stay(app, student):
    app.config['VPN_MODE'] = 'none'
    html = student.get('/launch').get_data(as_text=True)
    assert [(key, label) for key, label, _ in _tabs(html)] == [
        ('1', 'launch'), ('2', 'my labs'), ('4', 'koth')]
    assert student.get('/vpn').headers['Location'] == '/launch'


def test_names_of_the_site_and_of_people_are_text(app):
    app.config.update(SITE_NAME='Example Lab', SITE_BRAND_TAG=HOSTILE, SITE_ORG='Example University')
    html = _signed_in(app, HOSTILE).get('/launch').get_data(as_text=True)
    assert HOSTILE not in html
    assert '<title>Launch a lab - &lt;img' in html
    assert 'Example Lab</span></a>' in html
    assert 'Example University' in html


@pytest.mark.parametrize('contact, shown', [
    ('help@example.edu', '<a class="link" href="mailto:help@example.edu">help@example.edu</a>'),
    ('the help desk, room 3 <b>', 'the help desk, room 3 &lt;b&gt;'), ('', None)])
def test_people_who_cannot_sign_in_learn_whom_to_ask(app, client, contact, shown):
    app.config['SUPPORT_CONTACT'] = contact
    for path in ('/', '/register', '/reset-password'):
        html = client.get(path).get_data(as_text=True)
        assert ('Help:' in html) is bool(contact)
        assert shown is None or shown in html


# ---- Who is signed in --------------------------------------------------------

# Catches a second way out that says something else, and a bar that leaves the
# person out.
def test_the_top_bar_says_who_is_signed_in_and_signs_out(student, staff):
    for client, login, is_staff in ((student, 'student01', False), (staff, 'staff01', True)):
        html = client.get('/labs').get_data(as_text=True)
        bar = re.search(r'<header class="topbar">.*?</header>', html, re.S).group(0)
        who = re.search(r'<p class="topbar__who">(.*?)</p>', bar, re.S).group(1)
        assert re.sub(r'<[^>]+>', ' ', who).split() == [login, *(['staff'] if is_staff else [])]
        assert f'title="{login}"' in who
        assert html.count('data-sign-out') == bar.count('data-sign-out') == 1


# ---- Status bar --------------------------------------------------------------

def _status(client):
    html = client.get('/launch').get_data(as_text=True)
    bar = re.search(r'<footer.*?</footer>', html, re.S).group(0)
    left = re.search(r'data-seconds-left="(\d+)"', bar)
    return (re.search(r'no labs|\d+ labs?', bar).group(0), int(left.group(1)) if left else None)


def _machine(vmid, creator, template='lab a/attacker', minutes=60, **values):
    db.session.add(VMRecord(
        vmid=vmid, vm_name=f'vm-{vmid}', vm_type='qemu', node='node1', template_name=template,
        student_name='x', created_by_user_id=creator,
        expires_at=datetime.now() + timedelta(minutes=minutes), **values))


def test_status_bar_counts_the_labs_of_this_person(app, student):
    assert _status(student) == ('no labs', None)
    with app.app_context():
        me = User.query.filter_by(login_id='student01').one().id
        other = _user('student02')
        mine, theirs = (StudentGroup(name=name, display_name=name) for name in ('mine', 'theirs'))
        game = KothGame(name='game', deployment_group_name='lab a',
                        entry_vlan_tag=900, internal_vlan_tag=901)
        db.session.add_all([mine, theirs, game])
        db.session.flush()
        db.session.add(StudentGroupMember(group_id=mine.id, user_id=me))

        # One lab with two machines, and the group's lab of the same name.
        _machine(1, me, minutes=200, deployment_id='a')
        _machine(2, me, 'lab a/files', minutes=200, deployment_id='a')
        _machine(3, other, minutes=90, owner_group_id=mine.id)
        # None of these is a running lab of this person.
        _machine(4, other, minutes=5)
        _machine(5, me, 'lab b/x', minutes=5, owner_group_id=theirs.id)
        _machine(6, me, 'lab c/x', minutes=5, destroyed=True)
        _machine(7, me, 'lab d/x', minutes=-5)
        _machine(8, me, f'{FAILED_DEPLOY_MARKER}/lab e', minutes=5)
        _machine(9, me, 'lab f/x', minutes=5, koth_game_id=game.id)
        _machine(10, me, 'lab g/x', minutes=5, replaced_at=datetime.now())
        db.session.commit()

    labs, seconds = _status(student)
    assert labs == '2 labs'
    assert 89 * 60 < seconds <= 90 * 60


# Staff launch labs for groups they are not in; "my labs" shows these too.
def test_status_bar_counts_what_staff_launched_for_a_group(app, staff):
    with app.app_context():
        group = StudentGroup(name='team-1', display_name='Team 1')
        db.session.add(group)
        db.session.flush()
        _machine(1, User.query.one().id, owner_group_id=group.id)
        db.session.commit()
    assert _status(staff)[0] == '1 lab'


# Catches two launches that count as one because lab and group have the same name.
def test_the_same_lab_for_two_groups_is_two_labs(app, staff):
    with app.app_context():
        groups = [StudentGroup(name=name, display_name='Team') for name in ('team-1', 'team-2')]
        db.session.add_all(groups)
        db.session.flush()
        for number, group in enumerate(groups):
            _machine(number, User.query.one().id, owner_group_id=group.id, deployment_id=f'launch-{number}')
        db.session.commit()
    assert _status(staff)[0] == '2 labs'


# A page writes the sentence again when the labs change. Catches two wordings.
@pytest.mark.parametrize('minutes', [(), (200,), (200, 30)])
def test_the_script_says_about_the_labs_what_the_server_says(app, student, minutes):
    with app.app_context():
        me = User.query.one().id
        for number, left in enumerate(minutes):
            _machine(number, me, f'lab {number}/x', minutes=left)
        _machine(90, me, 'replaced/x', minutes=5, replaced_at=datetime.now())
        db.session.commit()

    def lab(launch, seconds, *notices, state='up', until_game_ends=False):
        return {'launch': launch, 'name': 'same name', 'group': None, 'seconds_left': seconds,
                'state': state, 'until_game_ends': until_game_ends, 'notices': [{'kind': notice, 'text': ''} for notice in notices]}

    def read(markup):
        text = re.sub(r'\s+', ' ', re.sub(r'<[^>]*>', ' ', markup)).strip()
        return re.sub(r' \d\d:\d\d$', '', text).replace(' ,', ','), 'class="warn"' in markup

    html = student.get('/launch').get_data(as_text=True)
    from_server = re.search(r'id="lab-summary">(.*?)</span>\s*<button', html, re.S).group(1)
    from_script = render_view('../core/lab_summary', 'labSummary', [
        *(lab(f'lab {number}', left * 60 - 1) for number, left in enumerate(minutes)),
        lab('expired', 0), lab('replaced', 300, 'replaced'), lab('game', 300, until_game_ends=True),
        lab('leftover', 300, state='being_removed')])
    assert read(from_script) == read(from_server)


def test_the_vpn_page_knows_whether_there_is_a_key_but_not_the_key(app, student):
    with app.app_context():
        User.query.one().headscale_key = 'hskey-secret'
        db.session.commit()
    assert 'hskey-secret' not in student.get('/vpn').get_data(as_text=True)


# ---- Markup ------------------------------------------------------------------

# Catches what a content security policy without exceptions would block.
def test_pages_have_no_inline_code_and_load_nothing_from_elsewhere(client, staff, student):
    pages = [staff.get(path).get_data(as_text=True)
             for path in EVERYONES_PAGES + STAFF_PAGES + ('/koth', '/admin/koth')]
    pages.append(student.get('/people').get_data(as_text=True))
    pages += [client.get(path).get_data(as_text=True) for path in ('/', '/register', '/reset-password')]
    for html in pages:
        assert not re.search(r'<style|\sstyle=|\son[a-z]+=', html)
        assert not re.search(r'<script(?![^>]*\ssrc=)', html)
        assert re.findall(r'(?:src|href)="(?![/#])([^"]*)"', html) == []
        assert not re.search(r'(?:src|href)="//', html)


# Catches a page that forgets the policy. That each page works with it is shown
# by the browser tests, which fail on every error in the console.
def test_every_page_may_load_from_the_portal_only(client, staff, student):
    answers = [client.get(path) for path in ('/', '/register', '/reset-password', '/no-such-page')]
    answers += [staff.get(path) for path in ('/launch', '/admin/koth')] + [student.get('/people')]
    for answer in answers:
        policy = dict(part.split(' ', 1) for part in
                      answer.headers['Content-Security-Policy'].split('; '))
        assert policy.pop('img-src') == "'self' data:"
        assert {policy.pop(name) for name in ('object-src', 'base-uri')} == {"'none'"}
        assert set(policy.values()) == {"'self'"}
        assert {'default-src', 'script-src', 'style-src', 'form-action', 'frame-ancestors'} <= set(policy)


# Catches the name of an attribute that a template takes from data.
def test_macros_only_write_known_attributes(app):
    with app.test_request_context():
        macros = app.jinja_env.get_template('macros/ui.html').module
        html = str(macros.button('copy', 'inline', data_copy=HOSTILE, aria_label='copy it', disabled=True))
        assert ' data-copy="&lt;img' in html and ' aria-label="copy it" disabled>' in html
        for name in ('onclick', 'style', 'formaction', 'x onclick'):
            with pytest.raises(UndefinedError, match='attribute_not_allowed'):
                macros.button('copy', **{name: 'x'})


# The preview shows it; the portal itself has nothing to show there.
def test_the_components_page_is_not_part_of_the_portal(staff):
    assert staff.get('/components').status_code == 404
    assert not list(TEMPLATES.rglob('components.html'))
