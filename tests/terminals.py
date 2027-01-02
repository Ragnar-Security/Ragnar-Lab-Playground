"""Terminals for the examples of jobs and labs in tests/fixtures/lab_api, whose own
examples are in terminals.json. Each job there stands for itself, so its text is
made from its steps here. The portal writes it while they happen."""

from datetime import datetime, timedelta

KINDS = {'running': 'begin', 'done': 'ok', 'failed': 'fail', 'unknown': 'unclear'}


def _line(number, kind, began, seconds, text, who=None):
    at = (datetime.fromisoformat(began) + timedelta(seconds=seconds)).isoformat()
    return {'n': number, 'kind': kind, 'at': at, 'seconds': seconds, 'who': who, 'text': text, 'until': None}


def box_of_job(job, who='student'):
    """The terminal of a job, as if nothing else had happened to its lab."""
    events = [('prompt', 0, f"{job['kind']} {job['lab']}", who)]
    for step in job['steps']:
        if step['state'] in KINDS:
            kind = 'unclear' if job['state'] == 'unconfirmed' and step['state'] == 'failed' else KINDS[step['state']]
            text = f"{step['text']}: {step['reason']}" if step['reason'] else step['text']
            events.append((kind, step['at'], text, None))
    if job['message']:
        kind = 'unclear' if job['state'] == 'unconfirmed' else 'fail'
        events.append((kind, job['seconds'], job['message'], None))
    ended = (job['kind'], job['state']) in (('launch', 'failed'), ('destroy', 'done'))
    return {'id': job['terminal'], 'launch': job['launch'], 'lab': job['lab'], 'group': job['group'],
            'ended': ended, 'can_hide': ended,
            'lines': [_line(number, kind, job['started_at'], seconds, text, who)
                      for number, (kind, seconds, text, who) in enumerate(events, 1)]}


def boxes_of(jobs):
    """One terminal for each that the jobs name, in their order."""
    boxes = {}
    for job in jobs:
        boxes.setdefault(job['terminal'], box_of_job(job))
    return list(boxes.values())


def only_new(boxes, after):
    """What the portal leaves out for ?after=<id>:<number>, given as a list."""
    known = dict(entry.rsplit(':', 1) for entry in after)
    return [{**box, 'lines': [line for line in box['lines'] if line['n'] > int(known.get(box['id'], 0))]}
            for box in boxes]
