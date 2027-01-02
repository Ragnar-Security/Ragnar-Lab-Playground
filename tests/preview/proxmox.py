"""The pretend Proxmox server of the preview."""

from proxmoxer.core import ResourceException

from tests.test_live_contract_guards import FakeProxmox

GIB = 1024 ** 3


class PretendProxmox(FakeProxmox):
    """Two nodes, and the machines that scenarios/seed.py adds."""

    def __init__(self):
        super().__init__()
        self.extra_nodes = ['node1', 'node2']
        self.node_memory = {'node1': {'total': 256 * GIB, 'used': 215 * GIB},
                            'node2': {'total': 256 * GIB, 'used': 233 * GIB}}

    def handle(self, method, parts, kwargs):
        if method == 'GET' and len(parts) == 5 and parts[2] == 'lxc' and parts[4] == 'interfaces':
            guest = self.guests.get(int(parts[3]))
            return [{'name': 'eth0', 'inet': f'{address}/24'}
                    for address in (guest['ips'] if guest else ())]
        try:
            return super().handle(method, parts, kwargs)
        except AssertionError as unknown:
            # The double does not know everything a server does.
            raise ResourceException(501, 'Not Implemented', str(unknown)) from unknown
