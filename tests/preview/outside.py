"""Keeps the preview apart from everything outside this computer.

- cut_off() forgets the settings of an operator, in the environment and in .env,
  and refuses every connection and every look-up of a name. Nothing of the
  portal may be imported before.
- replace_services() puts pretend ones in the place of the mail server, the
  webhook, the Proxmox server and the machines of a game, which the portal
  reaches without going through its backends.

A connection that is tried all the same is a mistake in the preview. Most of the
portal goes on when a server does not answer, so the request that tried it gets
an error that says so.
"""

import logging
import os
import re
import socket
import sys
from types import SimpleNamespace

from flask import g, has_request_context, jsonify

PORT = 5098
logger = logging.getLogger('preview')

# What Python, its libraries and a browser need. All else may be a setting of
# the portal.
_KEPT = re.compile(r'PATH|HOME|USER|LANG|LC_\w+|TZ|TMPDIR|LD_LIBRARY_PATH|VIRTUAL_ENV|'
                   r'(PYTHON|PLAYWRIGHT_|PREVIEW_)\w*')
_THIS_COMPUTER = {None, '', 'localhost', '127.0.0.1', '::1', '0.0.0.0', socket.gethostname()}


class OutsideConnection(ConnectionError):
    """The preview tried to reach something outside."""


def cut_off():
    for name in list(os.environ):
        if not _KEPT.fullmatch(name):
            del os.environ[name]
    os.environ['PYTHON_DOTENV_DISABLED'] = 'true'
    # Python calls this before every connection, whichever library makes it.
    sys.addaudithook(_refuse_connections)


def _refuse_connections(event, arguments):
    if event in ('socket.connect', 'socket.sendto', 'socket.sendmsg'):
        target = arguments[1]
        # sendmsg() names no address on a connection that exists.
        if target is None or (isinstance(target, tuple) and target[0] in _THIS_COMPUTER
                              and target[1] == PORT):
            return
    elif event in ('socket.getaddrinfo', 'socket.gethostbyname', 'socket.gethostbyaddr'):
        target = arguments[0]
        if (target.decode() if isinstance(target, bytes) else target) in _THIS_COMPUTER:
            return
    else:
        return
    logger.error('The preview tried to reach %s and was stopped', target, stack_info=True)
    if has_request_context():
        g.tried_to_reach = str(target)
    raise OutsideConnection(f'the preview must not reach {target}')


def replace_services(app, alert_log):
    """Needs the app, because the modules of the portal have to be imported."""
    from app import koth_scorer, network_protection, proxmox_service, tasks
    from tests.preview.proxmox import PretendProxmox

    os.environ.update({
        'SMTP_SERVER': 'mail.example.edu', 'SMTP_PORT': '587', 'SMTP_USERNAME': 'portal',
        'SMTP_PASSWORD': 'none', 'SMTP_FROM_EMAIL': 'portal@example.edu',
        'ADMIN_ALERT_EMAILS': 'staff@example.edu',
        'ALERT_WEBHOOK_URL': 'https://chat.example.edu/hook',
    })
    tasks.ALERT_LOG_FILE = str(alert_log)
    tasks.smtplib = SimpleNamespace(SMTP=_PretendMailServer)
    tasks.requests = SimpleNamespace(post=_pretend_post)

    server = PretendProxmox()
    proxmox_service.ProxmoxAPI = lambda *args, **kwargs: server
    # No jumpbox reports that it protects the networks of the groups.
    network_protection.deployment_refusal = lambda entry, internal: None
    koth_scorer.probe_port = lambda host, port, timeout=0: server.port_state(host, port)
    koth_scorer.probe_beacon = lambda host, port, timeout=0: server.listener_answer(host, port)

    @app.after_request
    def say_that_it_was_stopped(response):
        if 'tried_to_reach' not in g:
            return response
        stopped = jsonify({'success': False, 'error': (
            f'The preview tried to reach {g.tried_to_reach} and was stopped. '
            'It needs a pretend answer for this (tests/preview/outside.py).')})
        stopped.status_code = 500
        return stopped
    return server


class _PretendMailServer:
    def __init__(self, host, port, timeout=None):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *_error):
        return False

    def starttls(self):
        pass

    def login(self, name, password):
        pass

    def send_message(self, message):
        logger.warning('Not sent, this is a preview: mail to %s', message['To'])
        return {}


def _pretend_post(url, json=None, timeout=None):
    logger.warning('Not sent, this is a preview: message to %s', url)
    return SimpleNamespace(status_code=200, raise_for_status=lambda: None)
