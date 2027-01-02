"""How a person gets into a machine: facts from the catalog, never a guess.

Two optional keys of a machine:

    connect: {protocol: ssh, port: 22, username: student}
    start_here: "nmap -Pn {address}"

`connect` says what the login is. `protocol` is one of PROTOCOLS; `none` says
that the machine has no login. `start_here` is the first command that the page
offers instead of the one that follows from `connect`. It stays as it was
written; whatever is filled into a command is quoted for a shell.
"""

import re
import shlex
from typing import List, Mapping, Optional

# With the port each has when the catalog names none.
PROTOCOLS = {'ssh': 22, 'rdp': 3389, 'http': 80, 'https': 443, 'none': None}
START_HERE_LENGTH = 200
_PLACEHOLDER = re.compile(r'\{(address|username)\}')


def _has_control_character(text: str) -> bool:
    return any(ord(character) < 32 or ord(character) == 127 for character in text)


def _problems(template: Mapping) -> List[str]:
    connect, start_here = template.get('connect'), template.get('start_here')
    problems = []
    if connect is not None and not isinstance(connect, Mapping):
        problems.append('connect must be a mapping with a protocol')
    elif connect is not None:
        protocol, port = connect.get('protocol'), connect.get('port')
        username = connect.get('username')
        if not isinstance(protocol, str) or protocol not in PROTOCOLS:
            problems.append(f'connect: unknown protocol {protocol!r} '
                            f"(known: {', '.join(PROTOCOLS)})")
        # type(): YAML `true` is a bool, which is an int.
        if port is not None and (type(port) is not int or not 1 <= port <= 65535):
            problems.append(f'connect: port must be a number from 1 to 65535, got {port!r}')
        if username is not None and (not isinstance(username, str) or not username
                                     or _has_control_character(username)):
            problems.append('connect: username must be text without control characters')
        elif username is not None and username.startswith('-'):
            # A program would take it for one of its options.
            problems.append('connect: username must not begin with "-"')
    if start_here is not None and (
            not isinstance(start_here, str) or not start_here.strip()
            or len(start_here) > START_HERE_LENGTH or _has_control_character(start_here)):
        problems.append(f'start_here must be one line of at most {START_HERE_LENGTH} characters')
    elif start_here is not None and re.search(r'[{}]', _PLACEHOLDER.sub('', start_here)):
        problems.append('start_here knows only the placeholders {address} and {username}')
    return problems


def login_errors(group: Mapping) -> List[str]:
    """What is wrong with these keys in one deployment group, for staff."""
    errors = []
    for template in group.get('templates') or []:
        # A nested `proxmox:` block may bring its own.
        nested = template.get('proxmox')
        sources = [template, *([nested] if isinstance(nested, Mapping) else [])]
        for problem in [problem for source in sources for problem in _problems(source)]:
            errors.append(f"deployment_group {group.get('display_name', '<unnamed>')!r}: "
                          f"machine {template.get('name', '<unnamed>')!r}: {problem}")
    return errors


def connection_of(template: Optional[Mapping]) -> Optional[dict]:
    """{protocol, port, username} of a machine, or None when the catalog says
    nothing, or nothing that can be used."""
    connect = template.get('connect') if template else None
    if not isinstance(connect, Mapping) or any(
            problem.startswith('connect') for problem in _problems(template)):
        return None
    protocol = connect['protocol']
    return {'protocol': protocol,
            'port': None if protocol == 'none' else connect.get('port') or PROTOCOLS[protocol],
            'username': connect.get('username')}


def start_for(template: Optional[Mapping], address: Optional[str], *,
              masked: bool) -> Optional[dict]:
    """{kind, command}: the first command for a machine, or None without an
    address that a person can use, or without enough facts for a command."""
    if not template or not address or masked or _has_control_character(address):
        return None
    connection = connection_of(template) or {}
    protocol, username = connection.get('protocol'), connection.get('username')
    quoted, user = shlex.quote(address), shlex.quote(username or '')
    start_here = template.get('start_here')
    if start_here is not None and not any(
            problem.startswith('start_here') for problem in _problems(template)):
        if '{username}' in start_here and username is None:
            return None
        known = {'address': quoted, 'username': user}
        return {'kind': 'custom',
                'command': _PLACEHOLDER.sub(lambda found: known[found[1]], start_here)}
    if protocol in (None, 'none') or (protocol == 'ssh' and username is None):
        return None
    usual_port = connection['port'] == PROTOCOLS[protocol]
    port = connection['port']
    if protocol == 'ssh':
        command = f'ssh {user}@{quoted}' + ('' if usual_port else f' -p {port}')
    elif protocol == 'rdp':
        command = f'xfreerdp3 /v:{quoted}' + ('' if usual_port else f':{port}')
        command += f' /u:{user}' if username is not None else ''
    else:
        command = f'{protocol}://{address}' + ('' if usual_port else f':{port}') + '/'
    return {'kind': protocol, 'command': command}


def login_of(templates) -> Optional[str]:
    """One phrase about the login of a lab that does not run yet: that of the
    first machine a person gets to, or else of the first that has one."""
    known = [(not template.get('entry_point'), index, connection_of(template))
             for index, template in enumerate(templates)]
    known = sorted((entry for entry in known if entry[2]), key=lambda entry: entry[:2])
    if not known:
        return None
    connection = known[0][2]
    return (f"{connection['protocol']} as {connection['username']}" if connection['username']
            else connection['protocol'])
