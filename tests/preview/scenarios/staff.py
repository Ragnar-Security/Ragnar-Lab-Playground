"""Preview data for the staff pages (people, groups, settings) and the account
pages (sign in, register, reset password).

Sign in as "staff". On these pages, ?case= in the address shows what seeded data
cannot:

    ?case=empty     empty lists, and a lab catalog without errors
    ?case=refused   the portal refuses every change
    ?case=lost      every change is made, but its answer gets lost
    ?case=ask       /preview/signin and /preview/reset-password of a site
                    without self-service password reset

To try registration: login "staff-demo-new", SIS user ID 000000001. To try the
self-service reset: "staff-demo-sam", SIS user ID 000000002. The password of
every other demo account is its login.
"""

from datetime import datetime, timedelta
from urllib.parse import parse_qs, urlsplit

from flask import jsonify, make_response, redirect, render_template, request

from app.auth import get_authenticated_user
from app.models import StudentGroup, StudentGroupMember, StudentWhitelist, User, VMRecord, db
from app.page_context import safe_next
from app.vlan_allocator import allocate_pair

LONG_NAME = 'Extraordinarily-Long-Name-Without-Any-Space-In-It-0123456789'
HOSTILE_NAME = '<img src=x onerror="document.title=\'broken\'"> & "Co" </script>'
LONG_SLUG = 'staff-demo-' + 'a-very-long-slug-without-an-end-' * 2

# The pages whose requests ?case= changes
PAGES = {'/people', '/groups', '/settings', '/preview/signin', '/preview/register'}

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

    blue = _group('staff-demo-blue', 'Blue Team', [sam, robin], 'Two machines run for this group.')
    _group('staff-demo-red', 'Red Team', [kim])
    _group('staff-demo-empty', 'Nobody yet')
    _group('staff-demo-markup', HOSTILE_NAME, [markup], HOSTILE_NAME)
    _group(LONG_SLUG, LONG_NAME, [long], LONG_NAME * 3)
    if blue:
        db.session.add_all([VMRecord(
            vmid=990000 + number, vm_name=f'group-staff-demo-blue-{name}', vm_type='qemu',
            node='node1', template_name=f'lab a/{name}', student_name='staff-demo-blue',
            created_by_user_id=sam.id, owner_group_id=blue.id,
            expires_at=now + timedelta(hours=5)) for number, name in enumerate(('attacker', 'files'), 1)])
        db.session.commit()


def _case():
    """The ?case= of the page that asks, or of the page itself."""
    page = urlsplit(request.referrer or '')
    if request.method == 'GET' and request.path in PAGES | {'/preview/reset-password'}:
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


def _delete_group(group):
    """Deleting a group with machines needs a lab server; this only pretends it."""
    machines = VMRecord.query.filter_by(owner_group_id=group.id, destroyed=False).all()
    if machines and request.args.get('confirm_destroy') != '1':
        return jsonify({'error': 'Group has active VMs (or Proxmox orphans).',
                        'active_vm_count': len(machines), 'stranded_vm_count': 0}), 409
    for machine in machines:
        machine.destroyed, machine.destroyed_at = True, datetime.now()
        machine.owner_group_id = None
    db.session.delete(group)
    db.session.commit()
    return jsonify({'deleted': True, 'active_vms_destroyed': len(machines),
                    'stranded_vms_destroyed': 0})


def _before_request():
    case = _case()
    path = request.path
    if path == '/preview/signin' and get_authenticated_user() is not None:
        # As the real "/" does for whoever is signed in
        return redirect(safe_next(request.args.get('next')) or '/launch')
    if case == 'ask' and path in ('/preview/signin', '/preview/reset-password'):
        name = 'signin' if path == '/preview/signin' else 'reset_password'
        return render_template(f'pages/{name}.html', self_service_password_reset=False)
    if case == 'empty':
        if path == '/admin/students/full':
            return jsonify({'success': True, 'students': []})
        if path == '/admin/groups' and request.method == 'GET':
            return jsonify({'groups': []})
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
    if request.method == 'DELETE' and path.startswith('/admin/groups/') and path.count('/') == 3:
        group = db.session.get(StudentGroup, int(path.rsplit('/', 1)[1]))
        if group and group.name.startswith('staff-demo-'):
            return _delete_group(group)
    return None


def _after_request(response):
    if request.path == '/preview/reset-password':
        # As the real /reset-password does
        response.headers['Referrer-Policy'] = 'no-referrer'
    if request.method != 'GET' and response.status_code < 300 and _case() == 'lost':
        return make_response('The answer got lost.', 502)
    return response


def register(app):
    app.config['SELF_SERVICE_PASSWORD_RESET'] = True
    _seed()
    app.before_request(_before_request)
    app.after_request(_after_request)
