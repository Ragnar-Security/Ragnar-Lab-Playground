"""The pretend Proxmox server of the preview."""

import re
import time

import requests
from proxmoxer.core import ResourceException

from tests.test_live_contract_guards import FakeProxmox

GIB = 1024 ** 3

# How many seconds each kind of work takes at a pace of 1, by the last part of
# the address or the method
WORK_SECONDS = {'clone': 5, 'lxc': 3, 'start': 2, 'stop': 1, 'DELETE': 2}
# A machine that was started answers after the first of these, and has an address
# after the second.
ANSWERS_AFTER, ADDRESS_AFTER = 4, 8


def address_for(tag, number):
    """An address in the network of a VLAN tag, like those in the examples:
    10.101.4.x for 1101 and 10.201.4.x for 2101."""
    return f'10.{tag // 1000 * 100 + tag % 100}.{tag // 100 % 10 + 3}.{10 + number % 200}'


class PretendProxmox(FakeProxmox):
    """Two nodes, and the machines that scenarios/seed.py adds.

    Its work is done at once. With a `pace` of 1 it takes some seconds, so that
    somebody can watch a lab start.
    """

    def __init__(self):
        super().__init__()
        self.extra_nodes = ['node1', 'node2']
        self.node_memory = {'node1': {'total': 256 * GIB, 'used': 128 * GIB},
                            'node2': {'total': 256 * GIB, 'used': 160 * GIB}}
        self.pace = 0
        # Numbers of templates: copies of the first never start, and a request
        # to copy one of the second is never answered and has no effect.
        self.faulty_templates, self.silent_templates = set(), set()
        self._started = {}  # number of a machine that was started here -> when
        faulty = set()
        self._faulty = faulty
        self.fail_start = lambda guest: guest['vmid'] in faulty

    def handle(self, method, parts, kwargs):
        seconds = WORK_SECONDS.get(parts[-1] if method == 'POST' else method, 0)
        if seconds and self.pace:
            time.sleep(seconds * self.pace)
        if parts[-1] == 'clone':
            template = int(parts[3])
            if template in self.silent_templates:
                raise requests.exceptions.ReadTimeout('this server does not answer')
            if template in self.faulty_templates:
                self._faulty.add(int(kwargs['newid']))
        if len(parts) == 5 and parts[4] == 'interfaces' and parts[2] == 'lxc':
            self._give_address(int(parts[3]))
            guest = self.guests.get(int(parts[3]))
            return [{'name': 'eth0', 'inet': f'{address}/24'}
                    for address in (guest['ips'] if guest else ())]
        if parts[-1] == 'network-get-interfaces':
            self._give_address(int(parts[3]))
        if parts[-1] == 'ping' and not self._is_up(int(parts[3]), ANSWERS_AFTER):
            raise ResourceException(500, 'Internal Server Error', 'QEMU guest agent is not running')
        try:
            answer = super().handle(method, parts, kwargs)
        except AssertionError as unknown:
            # The double does not know everything a server does.
            raise ResourceException(501, 'Not Implemented', str(unknown)) from unknown
        if method == 'POST' and parts[-1] == 'start':
            self._started[int(parts[3])] = time.monotonic()
        return answer

    def _is_up(self, number, seconds):
        """Whether this machine has run for so long, or has always run."""
        began = self._started.get(number)
        return began is None or time.monotonic() - began >= seconds * self.pace

    def _give_address(self, number):
        guest = self.guests.get(number)
        if (self.pace and number in self._started and guest and not guest['ips']
                and self._is_up(number, ADDRESS_AFTER)):
            tag = re.search(r'tag=(\d+)', str(guest['config'].get('net0', '')))
            guest['ips'] = [address_for(int(tag.group(1)) if tag else 1100, number)]
