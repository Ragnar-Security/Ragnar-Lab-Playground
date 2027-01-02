"""Preview data for the staff pages (people, groups, access, settings) and the
account pages (sign in, register, reset password). /all-labs shows what
seed.py and the examples bring.

Sign in as "staff". On these pages, ?case= in the address shows what seeded data
cannot:

    ?case=empty     empty lists, and a lab catalog without errors
    ?case=errors    a lab catalog with many errors
    ?case=refused   the portal refuses every change
    ?case=lost      every change is made, but its answer gets lost
    ?case=ask       sign-in and reset pages of a site without self-service
                    password reset

To try registration: login "student09", SIS user ID 000000001. To try the
self-service reset: "student05", SIS user ID 000000002. The password of every
other account here is its login.
"""

import json
from datetime import datetime, timedelta
from urllib.parse import parse_qs, urlsplit

from flask import jsonify, make_response, render_template, request

from app.auth import get_authenticated_user
from app.models import (
    StudentGroup, StudentGroupMember, StudentLabAssignment, StudentWhitelist, User, db)
from app.vlan_allocator import allocate_pair

LONG_NAME = 'Extraordinarily-Long-Name-Without-Any-Space-In-It-0123456789'
HOSTILE_NAME = '<img src=x onerror="document.title=\'broken\'"> & "Co" </script>'
LONG_SLUG = 'a-very-long-slug-without-an-end-' * 2 + '0123456789'
# The group for which the preview pretends that machines run
WITH_MACHINES, MACHINES = 'section-a', 2

# The pages whose requests ?case= changes
PAGES = {'/people', '/groups', '/access', '/settings', '/', '/register'}

# The pages that look different without self-service password reset
WITHOUT_SELF_SERVICE = {'/': 'signin', '/reset-password': 'reset_password'}

CATALOG_ERRORS = [
    "deployment_groups[0] 'Scan one server': template_vmid is missing",
    f"group {HOSTILE_NAME}: unknown backend 'nowhere'",
    f'{LONG_NAME}: entry_point must be true on one machine',
]
CATALOG_NOTES = ["'Two networks' cannot run on Google Cloud: a machine has no machine_type"]


def _account(login, full_name, vlan=None, last_login=None, **values):
    user = User.query.filter_by(login_id=login).first()
    if user:
        return user
    user = User(login_id=login, full_name=full_name, session_version=1, last_login=last_login,
                entry_vlan_tag=vlan, internal_vlan_tag=vlan and vlan + 200, **values)
    user.set_password(login)
    db.session.add(user)
    return user


def _group(slug, display_name, members=(), description=None):
    if StudentGroup.query.filter_by(name=slug).first():
        return None
    entry, internal = allocate_pair(scope='group')
    group = StudentGroup(name=slug, display_name=display_name, description=description,
                         entry_vlan_tag=entry, internal_vlan_tag=internal)
    db.session.add(group)
    db.session.flush()
    db.session.add_all([StudentGroupMember(group_id=group.id, user_id=user.id) for user in members])
    db.session.commit()
    return group


def _choose(lab, people):
    """Opens a lab to `people` only."""
    if StudentLabAssignment.query.filter_by(deployment_group_name=lab).first():
        return
    db.session.flush()
    db.session.add_all([StudentLabAssignment(user_id=user.id, deployment_group_name=lab)
                        for user in people])
    db.session.commit()


def _seed_bad_names():
    """People and groups whose names are very long or hold markup."""
    markup = _account('name-with-markup', HOSTILE_NAME, email=HOSTILE_NAME,
                      last_login=datetime.now() - timedelta(days=400))
    long = _account('long-login-without-a-break-' * 2, LONG_NAME,
                    email=f'{LONG_NAME}@students.example.edu')
    _group('name-with-markup', HOSTILE_NAME, [markup], HOSTILE_NAME)
    _group(LONG_SLUG, LONG_NAME, [long], LONG_NAME * 3)
    return [long, markup]


def _seed(bad_names):
    now = datetime.now()
    amir = _account('student05', 'Amir Haddad', vlan=190, last_login=now)
    robin = _account('student06', 'Robin Park', vlan=191, last_login=now - timedelta(days=1))
    kim = _account('student07', 'Kim Fisher', vlan=192)
    _account('student08', 'Leo Marsh', vlan=193, disabled=True,
             last_login=now - timedelta(days=40))
    for login, sis in (('student09', '000000001'), ('student05', '000000002')):
        if not StudentWhitelist.query.filter_by(login_id=login).first():
            db.session.add(StudentWhitelist(
                login_id=login, sis_user_id=sis,
                full_name={'student05': 'Amir Haddad', 'student09': 'Nina Novak'}[login]))
    db.session.commit()

    _group(WITH_MACHINES, 'Section A', [amir, robin], 'This group has two pretend machines.')
    _group('section-b', 'Section B', [kim])
    _group('section-c', 'Section C', description='Nobody is in this group yet.')
    # Whoever signs in to look at the preview can launch it too.
    lookers = User.query.filter(User.login_id.in_(('student', 'player', 'newcomer'))).all()
    _choose('Cloud Database', [amir, robin, kim, *lookers])
    # A lab that the catalog no longer offers
    _choose('Last Term: Web Security', _seed_bad_names() if bad_names else [robin, kim])


def _case():
    """The ?case= of the page that asks, or of the page itself."""
    page = urlsplit(request.referrer or '')
    if request.method == 'GET' and request.path in PAGES | WITHOUT_SELF_SERVICE.keys():
        return request.args.get('case')
    if page.path not in PAGES:
        return None
    return parse_qs(page.query).get('case', [None])[0]


def _group_in_path():
    """The group that /admin/groups/<id>... names, or None."""
    parts = request.path.split('/')
    if parts[1:3] != ['admin', 'groups'] or len(parts) < 4 or not parts[3].isdigit():
        return None
    return db.session.get(StudentGroup, int(parts[3]))


def _pretend_machines():
    """What the portal answers about deleting a group, or a member, while two
    machines of the group run. None for any other request."""
    group = _group_in_path()
    if request.method != 'DELETE' or group is None or group.name != WITH_MACHINES:
        return None
    is_member = request.path.count('/') > 3
    if request.args.get('confirm_revoke' if is_member else 'confirm_destroy') != '1':
        return jsonify({'error': 'Group has active VMs.', 'active_vm_count': MACHINES,
                        'stranded_vm_count': 0}), 409
    if is_member:
        return None
    db.session.delete(group)
    db.session.commit()
    return jsonify({'deleted': True, 'active_vms_destroyed': MACHINES,
                    'stranded_vms_destroyed': 0})


def _before_request():
    case = _case()
    path = request.path
    signed_in_at_root = path == '/' and get_authenticated_user() is not None
    if case == 'ask' and path in WITHOUT_SELF_SERVICE and not signed_in_at_root:
        return render_template(f'pages/{WITHOUT_SELF_SERVICE[path]}.html',
                               self_service_password_reset=False)
    if case == 'empty':
        if path == '/admin/students/full':
            return jsonify({'success': True, 'students': []})
        if path == '/admin/groups' and request.method == 'GET':
            return jsonify({'groups': []})
        if path == '/admin/assignments' and request.method == 'GET':
            return jsonify({'success': True, 'assignments': []})
    if path == '/templates' and case in ('empty', 'errors'):
        errors, notes = ([], []) if case == 'empty' else (CATALOG_ERRORS, CATALOG_NOTES)
        return jsonify({'success': True, 'deployment_groups': [],
                        'config_errors': errors, 'config_notes': notes})
    if request.method == 'GET':
        return None
    if case == 'refused':
        return jsonify({'success': False, 'error':
                        'The preview refuses this change, to show what a refusal looks like.'}), 409
    return _pretend_machines()


def _after_request(response):
    group = _group_in_path()
    if (request.method == 'GET' and response.is_json and group is not None
            and group.name == WITH_MACHINES and request.path.count('/') == 3):
        answer = response.get_json()
        answer['group']['active_vm_count'] = MACHINES
        response.set_data(json.dumps(answer))
    if request.method != 'GET' and response.status_code < 300 and _case() == 'lost':
        return make_response('The answer got lost.', 502)
    return response


def register(app):
    app.config['SELF_SERVICE_PASSWORD_RESET'] = True
    _seed(app.extensions['preview_bad_names'])
    app.before_request(_before_request)
    app.after_request(_after_request)
