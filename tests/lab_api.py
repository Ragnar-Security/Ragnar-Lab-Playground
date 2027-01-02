"""The JSON of launching, destroying and listing labs, as the pages rely on it.

The files in tests/fixtures/lab_api hold an example of every state, answer and
refusal. They are the agreement between the two sides: the tests of the server
compare what it sends with the shapes below, and the tests of the pages render
the examples.

    from tests.lab_api import JOB, case, check

    check(client.get('/api/jobs').get_json()['jobs'][0], JOB)
    markup = render_view('jobs', 'jobView', case('jobs', 'failed')['job'])

Every example says in `shows` what it is there for, and in `viewer` who gets it:
"student", "staff" or "everyone". `scope` is the list it is in: "mine", or "all"
for what administrators only get with ?scope=all. An example of a terminal has
`snapshots`: the same box again and again, as it grows.

Rules that a shape cannot say:

- `path`: a line leads to a stop of hosts only if its `joined` is true: it is
  reached through the stop before it. That holds for the first stop after "you"
  or the router, and for a later one if a host is on both networks. It is never
  true for hosts whose `network` is null.
- `networks` of a lab with a deploy_order are, for students, those a machine has
  in every place the lab may run in, and null if the places differ: they would
  tell the place. Staff get the networks of a lab that runs as they are. The
  same holds for names, `entry`, the steps of a job and, before the launch, the
  login: students read what is the same in every place, or nothing.
- `hosts` of a job has the state of each machine while a launch runs and when
  it is done. It is empty for a destroy, for a launch that found its lab there
  already, and for one that ended otherwise: its machines are being removed, so
  none of these words would be true.
- `launch` of a job that launches is there as soon as the lab is recorded, which
  is a moment before the job ends: until then its `state` is "running".
- `request_key` of a job tells a page whose launch got no answer that this is the
  job of its own request. Sending the request again gives the same job.
- `state` of a step is "unknown" if it began and nobody knows whether it ended, as
  when the portal was restarted. A job can be done all the same: its machines are
  gone, which is what it was for.
- `next_look` of a launch that is not settled is when the portal can settle it at the
  earliest. null: it may be settled any minute, or there is nothing to settle.
- `terminal` of a job and of a lab is the id of the box that its text is in: one for
  the launch, every extension and the destroy of the same lab. It is there from
  the first second and never changes. A destroy of machines of several labs has
  a box of its own, which only administrators see.
- `lines` of a terminal only ever grow: what was sent once stays as it was, and is
  the beginning of every later answer. `n` counts from 1 without gaps.
  GET /api/jobs?after=<id>:<n> leaves out the lines up to `n`. `terminals` are in
  the order in which the boxes began, the newest first. A box that is not in an
  answer is over.
- `kind` of a line: "prompt" is what somebody asked for, by `who`, if the viewer may
  know; "begin", "ok", "fail" and "unclear" are about a step, and the last one
  of an action is about the whole of it; "note" is anything else that happened.
  `seconds` is the time since the action of the line began. `until` is the time
  the lab then runs until.
- `at` of a step is when it began, in seconds since the job did. `seconds` of the
  job is how long it runs, or ran.
- `state` of a lab: "up" if every machine runs, "partly" if some do, "off" if
  none does, "unknown" if nothing is known of any, "being_removed" for what a
  failed launch left behind. A machine without an address runs.
- `state` of a host is "up" only if its provider says that it runs. While one is
  still being started, or if the provider does not say, it is "unknown".
- `connect` are facts about the login; `start` is the first command, if there
  are enough facts for one. A `protocol` of "none" says that a machine has no
  login, null that nobody said.
"""

import json
from datetime import datetime
from functools import lru_cache
from pathlib import Path

FOLDER = Path(__file__).resolve().parent / 'fixtures' / 'lab_api'


@lru_cache(maxsize=None)
def _text(file):
    return (FOLDER / f'{file}.json').read_text(encoding='utf-8')


def cases(file) -> dict:
    """All examples of tests/fixtures/lab_api/<file>.json by name, as a copy."""
    return json.loads(_text(file))


def case(file, name) -> dict:
    return cases(file)[name]


# ---- Shapes ------------------------------------------------------------------
#
# A type stands for a value of exactly this type, a set for one of its values, a
# tuple for one of several shapes, a list for a list of its one shape, a dict for
# an object with exactly these keys. A key with "?" at its end may be missing.

def instant(value):
    """An instant with its offset from UTC, so that no browser has to guess."""
    return isinstance(value, str) and datetime.fromisoformat(value).utcoffset() is not None


TEXT_OR_NULL = (str, None)
NUMBER_OR_NULL = (int, None)
NETWORK = {'entry', 'internal'}
# null: not known
NETWORKS = ([NETWORK], None)

STOP = (
    {'kind': {'you'}, 'note': {'vpn', None}},
    {'kind': {'router'}, 'note': str},
    {'kind': {'hosts'}, 'network': NETWORK | {None}, 'joined': bool,
     'hosts': [{'name': str, 'entry': bool}]},
)

JOB = {
    'id': str, 'kind': {'launch', 'destroy'},
    'state': {'running', 'done', 'failed', 'unconfirmed'},
    'lab': str, 'group': TEXT_OR_NULL, 'launch': TEXT_OR_NULL,
    'terminal': str, 'started_at': instant, 'seconds': int,
    'path': [STOP],
    'hosts': [{'name': str, 'state': {
        'waiting', 'starting', 'start_requested', 'started', 'up', 'failed'}}],
    'steps': [{'text': str, 'state': {'waiting', 'running', 'done', 'failed', 'skipped', 'unknown'},
               'at': NUMBER_OR_NULL, 'reason': TEXT_OR_NULL}],
    'message': TEXT_OR_NULL, 'next_look': (instant, None),
    'retry': ({'deployment_group': str, 'deploy_for?': {'me', 'group'}, 'group_slug?': str}, None),
    # What the page that launched sent along, for the person who launched only.
    'request_key': TEXT_OR_NULL,
}
# What an administrator gets, whoever started the job.
STAFF_JOB = {**JOB, 'staff': {'owner': str, 'starter': str, 'detail': TEXT_OR_NULL}}

LINE = {'n': int, 'kind': {'prompt', 'begin', 'ok', 'fail', 'unclear', 'note'}, 'at': instant,
        'seconds': int, 'who': TEXT_OR_NULL, 'text': str, 'until': (instant, None)}
TERMINAL = {'id': str, 'launch': TEXT_OR_NULL, 'lab': str, 'group': TEXT_OR_NULL,
            # The lab is gone or did not start, and nothing is under way.
            'ended': bool,
            # Each person hides it for themselves, and not before it has ended.
            'can_hide': bool, 'lines': [LINE]}

RUNS_ON = ({'kind': {'proxmox', 'aws', 'gcp'}, 'name': str, 'region': TEXT_OR_NULL}, None)
CONNECT = ({'protocol': {'ssh', 'rdp', 'http', 'https'}, 'port': int, 'username': TEXT_OR_NULL},
           {'protocol': {'none'}, 'port': {None}, 'username': TEXT_OR_NULL}, None)
LAB_HOST = {
    'name': str, 'networks': NETWORKS, 'entry': bool,
    'state': {'up', 'off', 'no_address', 'unknown', 'broken'},
    'address': TEXT_OR_NULL, 'masked': bool, 'through': TEXT_OR_NULL,
    'connect': CONNECT,
    'start': ({'kind': {'ssh', 'rdp', 'http', 'https', 'custom'}, 'command': str}, None),
}
LAB = {
    'launch': str, 'terminal': str, 'name': str, 'group': TEXT_OR_NULL,
    'state': {'up', 'partly', 'off', 'unknown', 'being_removed'},
    'seconds_left': NUMBER_OR_NULL, 'until_game_ends': bool,
    'managed_by_staff': bool, 'can_extend': bool, 'can_destroy': bool,
    'runs_on': RUNS_ON, 'access_note': TEXT_OR_NULL,
    'notices': [{'kind': {'unreachable', 'replaced'}, 'text': str}],
    'path': [STOP], 'hosts': [LAB_HOST],
}
# With ?scope=all only, also for an administrator.
STAFF_LAB = {
    **LAB, 'staff': {'owner': str},
    'hosts': [{**LAB_HOST, 'staff': {
        'record_id': int, 'vmid': int, 'node': str, 'tier': NUMBER_OR_NULL}}],
}

UNSETTLED = {'deployment': str, 'machines': [{'vmid': int, 'node': str}], 'place': str,
             'owner': str, 'lab': str, 'since': instant, 'last_look': TEXT_OR_NULL,
             'next_look': (instant, None)}

_SIZE = {'name': str, 'type': TEXT_OR_NULL, 'memory': NUMBER_OR_NULL, 'cores': NUMBER_OR_NULL,
         'storage': NUMBER_OR_NULL, 'machine_type?': TEXT_OR_NULL}
# As the catalog has it. What the portal makes of it is in `connect` of a lab.
_CATALOG_CONNECT = ({'protocol': str, 'port?': int, 'username?': str}, None)
OFFERED_LAB = {
    'display_name': str, 'description': str, 'template_count': int, 'uptime_minutes': int,
    'extend_time_minutes': int, 'group_mode': bool, 'koth_mode': bool,
    'templates': [{**_SIZE, 'connect': _CATALOG_CONNECT}],
    'hosts': [{'name': str, 'networks': NETWORKS, 'entry': bool}],
    'path': [STOP], 'runs_on': RUNS_ON, 'login': TEXT_OR_NULL,
}
OFFER = {'success': {True}, 'deployment_groups': [OFFERED_LAB]}
STAFF_OFFER = {
    'success': {True},
    'deployment_groups': [{
        **OFFERED_LAB, 'admin_only': bool, 'self_launch?': {True},
        'templates': [{**_SIZE, 'connect': _CATALOG_CONNECT, 'alternatives?': [_SIZE]}]}],
    'config_errors': [str], 'config_notes?': [str],
}

REFUSAL = {'success': {False}, 'error': str, 'job?': (JOB, STAFF_JOB),
           'replacement_available?': {True}, 'replacement_confirmation?': str}


def check(value, shape, at='answer'):
    """Raises AssertionError naming the first place where `value` is not of
    `shape`, which includes every missing and every extra key."""
    if isinstance(shape, tuple):
        problems = []
        for option in shape:
            try:
                return check(value, option, at)
            except AssertionError as problem:
                problems.append(str(problem))
        raise AssertionError(f'{at} fits none of its shapes:\n  ' + '\n  '.join(problems))
    if isinstance(shape, dict):
        assert isinstance(value, dict), f'{at} is {value!r}, not an object'
        needed = {key for key in shape if not key.endswith('?')}
        allowed = {key.removesuffix('?') for key in shape}
        assert needed <= set(value), f'{at} lacks {sorted(needed - set(value))}'
        assert set(value) <= allowed, f'{at} has unknown {sorted(set(value) - allowed)}'
        for key, part in value.items():
            check(part, shape[key] if key in shape else shape[f'{key}?'], f'{at}.{key}')
    elif isinstance(shape, list):
        assert isinstance(value, list), f'{at} is {value!r}, not a list'
        for index, part in enumerate(value):
            check(part, shape[0], f'{at}[{index}]')
    elif isinstance(shape, (set, frozenset)):
        # By type as well: 1 == True.
        assert any(value is option or (type(value) is type(option) and value == option)
                   for option in shape), f'{at} is {value!r}, not one of {shape}'
    elif isinstance(shape, type):
        assert type(value) is shape, f'{at} is {value!r}, not of type {shape.__name__}'
    elif shape is None:
        assert value is None, f'{at} is {value!r}, not null'
    else:
        assert shape(value), f'{at} is {value!r}: {shape.__doc__}'
