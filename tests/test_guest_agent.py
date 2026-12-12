"""The guest agent calls readiness makes, against the answers Proxmox gives.

ping: 200 {"result": {}} is ready; 500 ("QEMU guest agent is not running")
is not ready yet; anything else fails at once. network-get-interfaces lists
each NIC's lowercase colon `hardware-address` and its `ip-addresses`; a
Windows loopback entry has no `hardware-address`, and Windows IPv6
link-local addresses carry a `%zone` suffix.
"""

import logging

import pytest
from proxmoxer.core import ResourceException

from app import guest_agent
from app.guest_agent import AgentUnavailable, agent_interfaces, agent_ping, bounded
from tests.test_live_contract_guards import FakeProxmox

NODE, VMID = 'node1', 700
LAB_MAC = '02:4c:00:00:c9:0a'
CANARY = 'canary-7f3a-body-text'


@pytest.fixture
def fake():
    api = FakeProxmox()
    api.add_guest(VMID, 'lab-vm', node=NODE, status='running')
    return api


def test_ping_200_ready_500_not_ready(fake):
    assert agent_ping(fake, NODE, VMID) is True
    fake.agent_down.add(VMID)
    assert agent_ping(fake, NODE, VMID) is False


# Catches an answer that can never become "ready" (no privilege, a broken
# proxy, an unexpected body) being waited out to the deadline.
@pytest.mark.parametrize('answer', [401, 403, 596, 'unexpected_200_body'])
def test_ping_other_answers_fail_at_once(fake, answer):
    fake.ping_answers[VMID] = {'result': {'unexpected': 1}} if answer == 'unexpected_200_body' else answer
    with pytest.raises(AgentUnavailable):
        agent_ping(fake, NODE, VMID)


# The reply shape measured on Ubuntu 24.04 and Windows Server 2022.
WINDOWS_INTERFACES = [
    {'name': 'Ethernet', 'hardware-address': 'bc:24:11:00:00:01', 'ip-addresses': [
        {'ip-address': 'fe80::1c2d:3e4f:5a6b:7c8d%7', 'ip-address-type': 'ipv6', 'prefix': 64},
        {'ip-address': '10.101.0.60', 'ip-address-type': 'ipv4', 'prefix': 24}]},
    {'name': 'Ethernet 2', 'hardware-address': LAB_MAC, 'ip-addresses': [
        {'ip-address': 'fe80::aa:bb%12', 'ip-address-type': 'ipv6', 'prefix': 64},
        {'ip-address': '10.101.1.10', 'ip-address-type': 'ipv4', 'prefix': 24}]},
    {'name': 'Loopback Pseudo-Interface 1', 'ip-addresses': [
        {'ip-address': '::1', 'ip-address-type': 'ipv6', 'prefix': 128},
        {'ip-address': '127.0.0.1', 'ip-address-type': 'ipv4', 'prefix': 8}]},
]


def test_interfaces_pairs_mac_and_ipv4_and_500_is_none(fake):
    fake.guests[VMID]['interfaces'] = WINDOWS_INTERFACES
    assert agent_interfaces(fake, NODE, VMID) == [
        ('bc:24:11:00:00:01', '10.101.0.60'), (LAB_MAC, '10.101.1.10')]
    fake.guests[VMID]['interfaces'] = [
        {'name': 'eth1', 'hardware-address': LAB_MAC.upper(),
         'ip-addresses': [{'ip-address': '10.101.1.10', 'ip-address-type': 'ipv4'}]}]
    assert agent_interfaces(fake, NODE, VMID) == [(LAB_MAC, '10.101.1.10')]
    fake.agent_down.add(VMID)
    assert agent_interfaces(fake, NODE, VMID) is None


@pytest.mark.parametrize('body', [[], 'x', {'result': 'x'}, {'result': [{'ip-addresses': 'x'}]}])
def test_interfaces_with_an_unexpected_shape_fail_at_once(fake, body, monkeypatch):
    monkeypatch.setattr(fake, 'handle', lambda method, parts, kwargs: body)
    with pytest.raises(AgentUnavailable):
        agent_interfaces(fake, NODE, VMID)


# Catches a response body (which an agent or a proxy fills) reaching a log
# line or an error string.
def test_agent_errors_carry_no_response_body(fake, caplog, monkeypatch):
    caplog.set_level(logging.DEBUG)

    def fails(method, parts, kwargs):
        raise ResourceException(403, 'Forbidden', CANARY)

    monkeypatch.setattr(fake, 'handle', fails)
    for call in (agent_ping, agent_interfaces):
        with pytest.raises(AgentUnavailable) as error:
            call(fake, NODE, VMID)
        assert CANARY not in str(error.value) and CANARY not in repr(error.value)
        assert error.value.__cause__ is None and error.value.__suppress_context__
    assert CANARY not in caplog.text


def test_bounded_is_noop_unpatched_and_times_out_patched(monkeypatch):
    import gevent

    with bounded(0.01):
        gevent.sleep(0.05)  # unpatched: no timer
    monkeypatch.setattr(guest_agent, '_socket_patched', lambda: True)
    with pytest.raises(guest_agent.CallTimedOut):
        with bounded(0.01):
            gevent.sleep(1)
