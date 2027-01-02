"""Cross-site request forgery: what another website can make a browser do here.

A forged request is one the browser itself labels as coming from elsewhere,
in Sec-Fetch-Site or, in browsers that do not send it, in Origin.
"""

import hashlib
import io

import pytest

from app import tasks
from app.models import StudentGroup, User, db

FORGED = [
    {'Sec-Fetch-Site': 'cross-site', 'Origin': 'https://evil.example'},
    {'Sec-Fetch-Site': 'cross-site'},
    {'Sec-Fetch-Site': 'same-site'},
    {'Sec-Fetch-Site': ''},
    # The browser's own verdict outranks a matching Origin.
    {'Sec-Fetch-Site': 'cross-site', 'Origin': 'https://lab.example.edu'},
    {'Origin': 'https://evil.example'},
    {'Origin': 'https://lab.example.edu.evil.example'},
    {'Origin': 'https://lab.example.edu:9443'},
    {'Origin': 'https://lab.example.edu@evil.example'},
    {'Origin': 'null'},
    {'Origin': 'http://['},
]
# TLS ends at the proxy, so the app sees http while the browser says https.
GENUINE = [
    {'Sec-Fetch-Site': 'same-origin', 'Origin': 'https://lab.example.edu'},
    {'Sec-Fetch-Site': 'none'},
    {'Origin': 'https://lab.example.edu'},
    {'Origin': 'http://LAB.example.edu'},
    {},
]
BASE = 'http://lab.example.edu'

GROUPS_YAML = b"""
groups:
  - name: forged-team
    display_name: Forged Team
    members: []
"""


@pytest.fixture
def accounts(app):
    with app.app_context():
        for login, is_admin in (('admin', True), ('student', False)):
            user = User(login_id=login, full_name=login, is_admin=is_admin)
            user.set_password('Correct-Horse-9')
            db.session.add(user)
        db.session.commit()
    return app


@pytest.fixture
def alerts(monkeypatch):
    """The test alerts that the portal has raised."""
    raised = []

    def log(*_):
        raised.append(True)
        return tasks.ALERT_SENT

    monkeypatch.setattr(tasks, '_log_alert_to_file', log)
    return raised


@pytest.fixture
def admin(accounts):
    client = accounts.test_client()
    assert client.post('/auth/login', base_url=BASE, json={
        'login_id': 'admin', 'password': 'Correct-Horse-9'}).get_json()['success']
    return client


def _sign_in_form(client, headers):
    return client.post('/auth/login', base_url=BASE, headers=headers, data={
        'login_id': 'student', 'password': 'Correct-Horse-9'})


def _alert_form(client, headers):
    """An administrator's form that does something: it raises a test alert."""
    return client.post('/admin/test-alerts', base_url=BASE, headers=headers,
                       data={'test_email': 'false', 'test_webhook': 'false'})


def _import_multipart(client, headers):
    return client.post('/admin/groups/yaml/apply', base_url=BASE, headers=headers,
                       content_type='multipart/form-data', data={
                           'file': (io.BytesIO(GROUPS_YAML), 'groups.yaml'),
                           'plan_token': hashlib.sha256(GROUPS_YAML).hexdigest()})


def _refused(response):
    body = response.get_json()
    return response.status_code == 403 and body['success'] is False and bool(body['error'])


@pytest.mark.parametrize('headers', FORGED, ids=str)
def test_another_site_cannot_sign_a_browser_in(accounts, headers):
    client = accounts.test_client()

    response = _sign_in_form(client, headers)

    assert _refused(response)
    assert client.get('/auth/check', base_url=BASE).get_json()['authenticated'] is False


@pytest.mark.parametrize('headers', FORGED, ids=str)
def test_another_site_cannot_submit_an_admin_form(admin, alerts, headers):
    assert _refused(_alert_form(admin, headers))
    assert alerts == []


@pytest.mark.parametrize('headers', FORGED, ids=str)
def test_another_site_cannot_submit_a_multipart_import(accounts, admin, headers):
    assert _refused(_import_multipart(admin, headers))
    with accounts.app_context():
        assert StudentGroup.query.count() == 0


@pytest.mark.parametrize('method, path', [
    ('POST', '/auth/register'),
    ('POST', '/auth/logout'),
    ('PUT', '/admin/groups/1'),
    ('DELETE', '/admin/groups/1'),
    ('PATCH', '/koth/api/games/1'),
    ('POST', '/create'),
    ('POST', '/extend'),
    ('POST', '/destroy'),
    ('POST', f'/api/terminals/{"a" * 32}/hide'),
    ('POST', f'/admin/unsettled/{"a" * 32}/clear'),
])
def test_every_changing_route_is_covered(accounts, admin, method, path):
    # Raises if there is no such route: another one would prove nothing.
    accounts.url_map.bind('lab.example.edu').match(path, method=method)
    assert _refused(admin.open(path, method=method, base_url=BASE,
                               headers={'Sec-Fetch-Site': 'cross-site'}))


@pytest.mark.parametrize('headers', GENUINE, ids=str)
def test_the_portals_own_requests_and_plain_clients_pass(accounts, admin, alerts, headers):
    assert _sign_in_form(accounts.test_client(), headers).get_json()['success'] is True
    assert _alert_form(admin, headers).get_json()['success'] is True
    assert alerts == [True]
    assert _import_multipart(admin, headers).status_code == 200
    with accounts.app_context():
        assert StudentGroup.query.one().name == 'forged-team'


# A published port other than 443, and a proxy that adds the default port.
@pytest.mark.parametrize('host, origin', [
    ('lab.example.edu:8443', 'https://lab.example.edu:8443'),
    ('localhost:5001', 'http://localhost:5001'),
    ('lab.example.edu:443', 'https://lab.example.edu'),
])
def test_origin_is_compared_with_the_port_the_browser_used(accounts, host, origin):
    response = accounts.test_client().post(
        '/auth/login', headers={'Host': host, 'Origin': origin},
        data={'login_id': 'student', 'password': 'Correct-Horse-9'})

    assert response.get_json()['success'] is True


def test_a_link_from_another_site_still_opens_the_portal(client):
    assert client.get('/', headers={'Sec-Fetch-Site': 'cross-site'}).status_code == 200
