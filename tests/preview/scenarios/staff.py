"""Preview data for the staff pages (people, groups, access, settings) and the
account pages (sign in, register, reset password). /machines shows what
seed.py and the examples bring.

Sign in as "staff". On these pages, ?case= in the address shows what seeded data
cannot:

    ?case=empty     empty lists, and a lab catalog without errors
    ?case=refused   the portal refuses every change
    ?case=lost      every change is made, but its answer gets lost
    ?case=ask       sign-in and reset pages of a site without self-service
                    password reset

The preview serves the new account pages at /, /register and /reset-password,
and under /preview/ as well.

To try registration: login "staff-demo-new", SIS user ID 000000001. To try the
self-service reset: "staff-demo-sam", SIS user ID 000000002. The password of
every other demo account is its login.
"""

import json
from datetime import datetime, timedelta
from urllib.parse import parse_qs, urlsplit

from flask import jsonify, make_response, redirect, render_template, request

from app.auth import get_authenticated_user
from app.models import (
    StudentGroup, StudentGroupMember, StudentLabAssignment, StudentWhitelist, User, db)
from app.page_context import safe_next
from app.vlan_allocator import allocate_pair
from tests.lab_api import cases
from tests.preview.account_pages import serve_new_account_pages

LONG_NAME = 'Extraordinarily-Long-Name-Without-Any-Space-In-It-0123456789'
HOSTILE_NAME = '<img src=x onerror="document.title=\'broken\'"> & "Co" </script>'
LONG_SLUG = 'staff-demo-' + 'a-very-long-slug-without-an-end-' * 2
# The group for which the preview pretends that machines run
WITH_MACHINES, MACHINES = 'staff-demo-blue', 2

# The pages whose requests ?case= changes
PAGES = {'/people', '/groups', '/access', '/settings', '/', '/register', '/preview/signin',
         '/preview/register'}

# The pages that look different without self-service password reset
WITHOUT_SELF_SERVICE = {'/': 'signin', '/preview/signin': 'signin',
                        '/reset-password': 'reset_password', '/preview/reset-password': 'reset_password'}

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


def _seed():
    now = datetime.now()
    sam = _account('staff-demo-sam', 'Sam Sample', vlan=190, last_login=now)
    robin = _account('staff-demo-robin', 'Robin Test', vlan=191, last_login=now - timedelta(days=1))
    kim = _account('staff-demo-kim', 'Kim Placeholder', vlan=192)
    _account('staff-demo-former', 'Lee Former', vlan=193, disabled=True,
             last_login=now - timedelta(days=40))
    markup = _account('staff-demo-markup', HOSTILE_NAME, email=HOSTILE_NAME,
                      last_login=now - timedelta(days=400))
    long = _account('staff-demo-' + 'long-login-without-a-break-' * 2, LONG_NAME,
                    email=f'{LONG_NAME}@students.example.edu')
    for login, sis in (('staff-demo-new', '000000001'), ('staff-demo-sam', '000000002')):
        if not StudentWhitelist.query.filter_by(login_id=login).first():
            db.session.add(StudentWhitelist(login_id=login, sis_user_id=sis, full_name='Demo Person'))
    db.session.commit()

    _group(WITH_MACHINES, 'Blue Team', [sam, robin], 'This group has two pretend machines.')
    _group('staff-demo-red', 'Red Team', [kim])
    _group('staff-demo-empty', 'Nobody yet')
    _group('staff-demo-markup', HOSTILE_NAME, [markup], HOSTILE_NAME)
    _group(LONG_SLUG, LONG_NAME, [long], LONG_NAME * 3)
    _choose('Cloud Database', [sam, robin, kim])
    # A lab that the catalog no longer offers
    _choose('Last Term: Web Security', [long, markup])


def _case():
    """The ?case= of the page that asks, or of the page itself."""
    page = urlsplit(request.referrer or '')
    if request.method == 'GET' and request.path in PAGES | WITHOUT_SELF_SERVICE.keys():
        return request.args.get('case')
    if page.path not in PAGES:
        return None
    return parse_qs(page.query).get('case', [None])[0]


def _test_alerts():
    """Pretend results, so that the preview never sends a message, even where
    mail is configured."""
    def outcome(channel, result):
        if request.form.get(f'test_{channel}') != 'true':
            return {'status': 'skipped', 'sent': False, 'error': 'Not requested'}
        return result

    return jsonify({'success': False, 'results': {
        'file': {'status': 'sent', 'logged': True},
        'database': {'status': 'sent', 'created': True},
        'email': outcome('email', {'status': 'sent', 'sent': True}),
        'webhook': outcome('webhook', {'status': 'failed', 'sent': False, 'error': 'HTTPError, HTTP 404'}),
    }})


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
    if path == '/preview/signin' and get_authenticated_user() is not None:
        # As the real "/" does for whoever is signed in
        return redirect(safe_next(request.args.get('next')) or '/launch')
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
        if path == '/templates' and urlsplit(request.referrer or '').path == '/access':
            return jsonify({'success': True, 'deployment_groups': []})
    if case != 'empty' and path == '/templates' and urlsplit(request.referrer or '').path == '/access':
        # The portal's own answer does not say yet which labs are for staff.
        return jsonify(cases('templates')['staff']['answer'])
    if path == '/templates' and urlsplit(request.referrer or '').path == '/settings':
        errors, notes = ([], []) if case == 'empty' else (CATALOG_ERRORS, CATALOG_NOTES)
        return jsonify({'success': True, 'deployment_groups': [],
                        'config_errors': errors, 'config_notes': notes})
    if request.method == 'GET':
        return None
    if case == 'refused':
        return jsonify({'success': False, 'error':
                        'The preview refuses this change, to show what a refusal looks like.'}), 409
    if path == '/admin/test-alerts':
        return _test_alerts()
    return _pretend_machines()


def _after_request(response):
    group = _group_in_path()
    if (request.method == 'GET' and response.is_json and group is not None
            and group.name == WITH_MACHINES and request.path.count('/') == 3):
        answer = response.get_json()
        answer['group']['active_vm_count'] = MACHINES
        response.set_data(json.dumps(answer))
    if request.path == '/preview/reset-password':
        # As the real /reset-password does
        response.headers['Referrer-Policy'] = 'no-referrer'
    if request.method != 'GET' and response.status_code < 300 and _case() == 'lost':
        return make_response('The answer got lost.', 502)
    return response


def register(app):
    app.config['SELF_SERVICE_PASSWORD_RESET'] = True
    serve_new_account_pages(app)
    _seed()
    app.before_request(_before_request)
    app.after_request(_after_request)
