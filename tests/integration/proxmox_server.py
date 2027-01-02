"""A pretend Proxmox server with the API of a real one, over HTTPS.

The portal reaches it with its ordinary client and its ordinary settings. It is
not part of the portal's process, so it goes on with its work when the portal is
killed, and a test can hold a piece of work, or switch the server off.
"""

import json
import threading
from contextlib import contextmanager

from proxmoxer.core import ResourceException
from werkzeug.serving import make_server
from werkzeug.wrappers import Request, Response

from tests.preview.proxmox import PretendProxmox

API = '/api2/json/'


class ProxmoxServer:
    """Use it as a context manager. `cluster` is what the server knows."""

    def __init__(self):
        self.cluster = PretendProxmox()
        self._may_go_on = {}  # kind of work that is held -> the event that ends it
        self._arrived = {}
        self._server = None
        self.port = 0

    def __enter__(self):
        self.switch_on()
        return self

    def __exit__(self, *_error):
        self.switch_off()

    def switch_on(self):
        self._server = make_server('127.0.0.1', self.port, self._answer, threaded=True,
                                   ssl_context='adhoc')
        self.port = self._server.server_port
        threading.Thread(target=self._server.serve_forever, daemon=True).start()

    def switch_off(self):
        """Nobody answers at its address any more."""
        self._server.shutdown()
        self._server.server_close()

    @contextmanager
    def hold(self, work):
        """While this is open, the server has accepted `work`, and neither does it
        nor answers: 'clone', or 'DELETE' for the removal of a machine. Yields a
        function that waits until a request for it has arrived."""
        go_on, arrived = threading.Event(), threading.Event()
        self._may_go_on[work], self._arrived[work] = go_on, arrived

        def wait_for_request():
            assert arrived.wait(20), f'no request for {work}'
        try:
            yield wait_for_request
        finally:
            del self._may_go_on[work]
            go_on.set()

    def machines(self):
        """The names of the machines that are not templates."""
        return sorted(guest['name'] for guest in self.cluster.guests.values() if not guest['template'])

    @Request.application
    def _answer(self, request):
        parts = tuple(request.path.removeprefix(API).split('/'))
        if parts == ('access', 'ticket'):
            return _data({'ticket': 'PVE:portal', 'CSRFPreventionToken': 'token', 'username': 'portal'})
        if parts == ('version',):
            return _data({'version': '8.2'})
        work = parts[-1] if request.method == 'POST' else request.method
        if work in self._may_go_on:
            go_on = self._may_go_on[work]
            self._arrived[work].set()
            go_on.wait(60)
        try:
            return _data(self.cluster.handle(request.method, parts, request.values.to_dict()))
        except ResourceException as error:
            # Proxmox writes the reason into the status line.
            return Response(status=f'{error.status_code} {error.content or error.status_message}')


def _data(value):
    return Response(json.dumps({'data': value}), content_type='application/json')
