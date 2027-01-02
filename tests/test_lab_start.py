"""The first command for a machine, and the keys of the catalog behind it."""

import pytest

from app.lab_start import connection_of, login_errors, login_of, start_for
from app.template_manager import name_errors

SSH = {'protocol': 'ssh', 'port': 22, 'username': 'student'}


def _command(connect=None, address='10.4.0.5', masked=False, **keys):
    found = start_for({'connect': connect, **keys}, address, masked=masked)
    return found and (found['kind'], found['command'])


@pytest.mark.parametrize('connect, command', [
    (SSH, ('ssh', 'ssh student@10.4.0.5')),
    ({**SSH, 'port': 2222}, ('ssh', 'ssh student@10.4.0.5 -p 2222')),
    ({'protocol': 'ssh', 'username': 'student'}, ('ssh', 'ssh student@10.4.0.5')),
    ({'protocol': 'rdp', 'username': 'lab user'}, ('rdp', "xfreerdp3 /v:10.4.0.5 /u:'lab user'")),
    ({'protocol': 'rdp', 'port': 3390}, ('rdp', 'xfreerdp3 /v:10.4.0.5:3390')),
    ({'protocol': 'http'}, ('http', 'http://10.4.0.5/')),
    ({'protocol': 'https', 'port': 8443}, ('https', 'https://10.4.0.5:8443/')),
    # Not enough facts
    ({'protocol': 'ssh', 'port': 22}, None), ({'protocol': 'none'}, None), (None, None)])
def test_the_command_follows_from_the_login(connect, command):
    assert _command(connect) == command


def test_a_line_of_the_catalog_comes_first():
    line = 'nmap -Pn {address} | grep {username}'
    assert _command(SSH, start_here=line) == ('custom', 'nmap -Pn 10.4.0.5 | grep student')
    # A name that this line needs and nobody has given
    assert _command({'protocol': 'ssh'}, start_here=line) is None
    assert _command(start_here='nmap {address}') == ('custom', 'nmap 10.4.0.5')


# Catches a command that runs something else when it is pasted.
def test_what_is_filled_in_is_quoted_for_a_shell():
    evil = {'protocol': 'ssh', 'username': "x'; reboot #"}
    quoted = "'x'\"'\"'; reboot #'"
    assert _command(evil) == ('ssh', f'ssh {quoted}@10.4.0.5')
    assert _command(evil, start_here='run {username}') == ('custom', f'run {quoted}')


@pytest.mark.parametrize('address, masked', [(None, False), ('10.4.0.xxx', True), ('10.4\n.1', False)])
def test_there_is_no_command_without_an_address_to_use(address, masked):
    assert _command(SSH, address, masked) is None
    assert _command(SSH, address, masked, start_here='nmap {address}') is None


def test_the_facts_about_a_login():
    assert connection_of({'connect': {'protocol': 'rdp'}}) == {
        'protocol': 'rdp', 'port': 3389, 'username': None}
    assert connection_of({'connect': {'protocol': 'none', 'port': 22}}) == {
        'protocol': 'none', 'port': None, 'username': None}
    assert connection_of({}) is None and connection_of(None) is None


def test_the_login_of_a_lab_is_that_of_the_way_in():
    inner = {'connect': {'protocol': 'rdp', 'username': 'admin'}}
    assert login_of([inner, {'entry_point': True, 'connect': SSH}]) == 'ssh as student'
    assert login_of([{'entry_point': True}, inner]) == 'rdp as admin'
    assert login_of([{'entry_point': True, 'connect': {'protocol': 'https'}}]) == 'https'
    assert login_of([{'entry_point': True}]) is None


@pytest.mark.parametrize('machine, told', [
    ({'connect': {'protocol': 'telnet'}}, "unknown protocol 'telnet'"),
    ({'connect': 'ssh'}, 'must be a mapping'), ({'connect': {'port': 22}}, 'unknown protocol None'),
    ({'connect': {**SSH, 'port': 70000}}, 'port must be'),
    ({'connect': {**SSH, 'port': True}}, 'port must be'),
    ({'connect': {**SSH, 'username': 'a\nb'}}, 'username must be'),
    ({'connect': {**SSH, 'username': '-oProxyCommand=x'}}, 'must not begin'),
    ({'start_here': 'a\nb'}, 'start_here must be one line'),
    ({'start_here': 'x' * 201}, 'start_here must be one line'),
    ({'start_here': 'nmap {host}'}, 'knows only the placeholders'),
    ({'proxmox': {'connect': {'protocol': 'vnc'}}}, "unknown protocol 'vnc'")])
def test_a_mistake_is_told_to_staff_and_never_guessed(machine, told):
    [error] = login_errors({'display_name': 'Lab', 'templates': [{'name': 'web', **machine}]})
    assert error.startswith("deployment_group 'Lab': machine 'web': ") and told in error
    if 'proxmox' not in machine:
        assert start_for(machine, '10.4.0.5', masked=False) is None


def test_names_hold_no_control_characters():
    labs = [{'display_name': 'Good <Lab>', 'templates': [{'name': 'web 1'}]},
            {'display_name': 'Bad\x1b[2JLab', 'templates': [
                {'name': 'web'}, {'name': 'a\nb', 'proxmox': {'name': 'c\u2028d'}}]}]
    first, second, third = name_errors({'deployment_groups': labs})
    assert first.startswith("deployment_group 2 ('Bad\\x1b[2JLab')")
    assert "machine 2 ('a\\nb')" in second and "machine 2 ('c\\u2028d')" in third
    assert all(error.isprintable() for error in (first, second, third))
