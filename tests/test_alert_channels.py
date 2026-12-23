"""What an administrator learns from "Test Alerts", and what a failed webhook
send leaves behind in the log."""

import logging
import smtplib
from types import SimpleNamespace
from unittest.mock import patch

import pytest
import requests

import app.tasks as vm_tasks
from app.models import AdminAlert, User, db

SECRET_PATH = '/services/T000/B000/credential-in-the-path'
WEBHOOK = 'https://hooks.example.edu' + SECRET_PATH
BODY = 'response-body-with-details'
SMTP_ENV = {
    'SMTP_SERVER': 'smtp.example.edu', 'SMTP_PORT': '587',
    'SMTP_USERNAME': 'alerts@example.edu', 'SMTP_PASSWORD': 'smtp-secret',
    'SMTP_FROM_EMAIL': 'alerts@example.edu', 'ADMIN_ALERT_EMAILS': 'admin@example.edu',
}


VM = {
    'vmid': 100, 'vm_name': 'box', 'vm_type': 'lxc', 'node': 'pve', 'student_name': 'alice',
    'template_name': 'lab/box', 'deletion_retry_count': 5,
    'created_at': '2026-01-01T10:00:00', 'expires_at': '2026-01-01T12:00:00',
}


def _webhook_answers(status):
    response = requests.Response()
    response.status_code = status
    response.url = WEBHOOK
    response.reason = BODY
    response._content = BODY.encode()
    return lambda *args, **kwargs: response


def _webhook_unreachable(*args, **kwargs):
    raise requests.ConnectionError(
        f"HTTPSConnectionPool(host='hooks.example.edu', port=443): "
        f"Max retries exceeded with url: {SECRET_PATH}")


@pytest.fixture
def admin(app, monkeypatch, tmp_path):
    for name in (*SMTP_ENV, 'ALERT_WEBHOOK_URL', 'ALERT_WEBHOOK_TYPE'):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(vm_tasks, 'ALERT_LOG_FILE', str(tmp_path / 'failed.log'))
    with app.app_context():
        user = User(login_id='admin', full_name='Admin', is_admin=True)
        user.set_password('pw')
        db.session.add(user)
        db.session.commit()
    client = app.test_client()
    client.post('/auth/login', json={'login_id': 'admin', 'password': 'pw'})
    return client


def _test_alerts(client, **form):
    response = client.post('/admin/test-alerts', data=form)
    assert response.status_code == 200
    return response


def _statuses(response):
    return {name: result['status']
            for name, result in response.get_json()['results'].items()}


def test_unconfigured_channels_are_reported_as_skipped(app, admin):
    response = _test_alerts(admin)

    assert _statuses(response) == {'file': 'sent', 'database': 'sent',
                                   'email': 'skipped', 'webhook': 'skipped'}
    results = response.get_json()['results']
    assert results['email']['sent'] is False and results['webhook']['sent'] is False
    assert results['email']['error'] and results['webhook']['error']
    assert response.get_json()['success'] is True
    with app.app_context():
        assert AdminAlert.query.count() == 1


def test_delivered_channels_are_reported_as_sent(admin, monkeypatch):
    for name, value in {**SMTP_ENV, 'ALERT_WEBHOOK_URL': WEBHOOK}.items():
        monkeypatch.setenv(name, value)

    with patch('app.tasks.smtplib.SMTP'), \
         patch('app.tasks.requests.post', side_effect=_webhook_answers(204)):
        response = _test_alerts(admin)

    assert set(_statuses(response).values()) == {'sent'}


# A retry would repeat the alert to the recipients who already have it.
def test_refused_recipients_are_named_and_the_alert_is_not_retried(app, admin, monkeypatch):
    from app.alert_outbox import dispatch_pending_alerts, enqueue_alert
    monkeypatch.setenv('ADMIN_ALERT_EMAILS', 'admin@example.edu,gone@example.edu')
    for name, value in SMTP_ENV.items():
        if name != 'ADMIN_ALERT_EMAILS':
            monkeypatch.setenv(name, value)

    with patch('app.tasks.smtplib.SMTP') as smtp:
        send = smtp.return_value.__enter__.return_value.send_message
        send.return_value = {'gone@example.edu': (550, b'no such user')}
        response = _test_alerts(admin)
        with app.app_context():
            row = enqueue_alert(alert_type='test', severity='critical', message='m', vm=VM,
                                channels=('email',))
            db.session.commit()
            assert dispatch_pending_alerts() == 1
            assert row.status == 'sent'

    email = response.get_json()['results']['email']
    assert (email['status'], email['sent']) == ('partial', False)
    assert 'gone@example.edu' in email['error'] and 'admin@' not in email['error']
    assert response.get_json()['success'] is False


def test_channels_not_asked_for_are_not_tried(admin, monkeypatch):
    monkeypatch.setenv('ALERT_WEBHOOK_URL', WEBHOOK)

    with patch('app.tasks.requests.post') as post:
        response = _test_alerts(admin, test_email='false', test_webhook='false')

    post.assert_not_called()
    assert _statuses(response)['email'] == _statuses(response)['webhook'] == 'skipped'


def test_failed_channels_are_reported_as_failed(app, admin, monkeypatch, tmp_path):
    for name, value in {**SMTP_ENV, 'ALERT_WEBHOOK_URL': WEBHOOK}.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setattr(vm_tasks, 'ALERT_LOG_FILE', str(tmp_path / 'absent' / 'failed.log'))
    refused = smtplib.SMTPAuthenticationError(535, b'bad credentials')
    with app.app_context():
        AdminAlert.__table__.drop(db.engine)

    try:
        with patch('app.tasks.smtplib.SMTP', side_effect=refused), \
             patch('app.tasks.requests.post', side_effect=_webhook_answers(404)):
            response = _test_alerts(admin)
    finally:
        with app.app_context():
            AdminAlert.__table__.create(db.engine)

    body = response.get_json()
    assert set(_statuses(response).values()) == {'failed'}
    assert body['success'] is False
    assert body['results']['file']['logged'] is False
    assert body['results']['database']['created'] is False
    assert '535' in body['results']['email']['error']
    assert '404' in body['results']['webhook']['error']


@pytest.mark.parametrize('webhook_type', ['slack', 'discord'])
@pytest.mark.parametrize('post, expected', [
    (_webhook_answers(500), ('HTTPError', '500')),
    (_webhook_unreachable, ('ConnectionError',)),
], ids=['http-error', 'unreachable'])
def test_a_failed_send_never_reveals_the_webhook(
        app, admin, monkeypatch, caplog, webhook_type, post, expected):
    from app.routes.admin import _send_config_issue_webhook
    monkeypatch.setenv('ALERT_WEBHOOK_URL', WEBHOOK)
    monkeypatch.setenv('ALERT_WEBHOOK_TYPE', webhook_type)
    vm = SimpleNamespace(vmid=990017, vm_name='box', node='pve', student_name='alice')

    with caplog.at_level(logging.DEBUG), patch('requests.post', side_effect=post):
        response = _test_alerts(admin, test_email='false')
        deletion_log = caplog.text
        caplog.clear()
        with app.app_context():
            _send_config_issue_webhook(vm, 'config unreadable')
        config_log = caplog.text

    for text in (response.get_data(as_text=True), deletion_log, config_log):
        assert 'credential-in-the-path' not in text
        assert BODY not in text
        for word in expected:
            assert word in text
    assert webhook_type in deletion_log and webhook_type in config_log
