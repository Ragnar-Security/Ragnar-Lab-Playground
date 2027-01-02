"""Answers of the preview that come from tests/fixtures/lab_api.

The pages for launching and watching labs ask for /api/jobs, /api/labs and
/templates, and send launches, destroys and extensions. The preview answers
with examples:

- always, while the portal itself has no /api/labs. A launch, a destroy or a
  replacement can then be followed to its end: sequences.json says which
  examples the lists show how many seconds after it was accepted.
- for a page whose address names examples, also afterwards: /labs?case=failed
  shows the example "failed" and nothing else. Several names stand with commas
  between them, and "all" means every example the account may see. An example
  of a refusal is the answer to what it refuses: open /launch?case=just_started
  and press Launch.

Nobody gets an example that is for another account, or for the list of all labs
when they ask for their own. /preview/cases lists all examples with a link to
each.
"""

import re
import time
from urllib.parse import parse_qs, urlsplit

from flask import jsonify, request, session

from app.auth import get_authenticated_user
from app.page_context import render_page
from app.routes.pages import page_login_required
from tests.lab_api import cases

# What somebody sees who names no example and has not changed anything. The labs
# have the same numbers as the machines that scenarios/seed.py puts into the
# database.
STUDENT_JOBS = ('running_ordered', 'failed')
STUDENT_LABS = ('up', 'ends_soon', 'recon', 'group_through', 'staff_managed', 'long_name',
                'hostile_name')
STAFF_JOBS = ('staff_bulk_running', 'staff_failed')
STAFF_LABS = ('launched_by_staff',)
ALL_JOBS = ('staff_running', 'staff_unconfirmed', 'staff_bulk_running', 'staff_failed')
UNSETTLED = ('after_restart', 'not_provable', 'hostile_name')

# These pages have examples of their own, which scenarios/ brings.
OTHER_PAGES = re.compile(r'/people|/groups|/access|/settings|/preview/.*')
LISTS = ('jobs', 'labs', 'templates', 'unsettled')


def register(app, preview):
    """Put the examples in front of the routes of the portal."""
    # Until launching answers with a job, the portal's own answers cannot show one.
    # Both change together, and /list goes with them: then only the first
    # condition is left.
    paths = {rule.rule for rule in app.url_map.iter_rules()}
    has_own_answers = '/api/labs' in paths and '/list' not in paths

    @app.before_request
    def answer_with_examples():
        page = urlsplit(request.headers.get('Referer', ''))
        if (OTHER_PAGES.fullmatch(page.path)
                or not any(map(_is_about_this_request, _whole_answers().values()))):
            return None
        query = request.args.get('case') or parse_qs(page.query).get('case', [''])[0]
        names = [name for name in query.split(',') if name]
        if not names and has_own_answers:
            return None
        user = get_authenticated_user()
        if user is None:
            return _whole_answer('signed_out')
        return _answer(names, 'staff' if user.is_admin else 'student')

    @preview.route('/preview/cases')
    @page_login_required
    def example_list(user):
        return render_page('cases.html', user, 'labs', files={
            file: [(name, _page_for(file, example), example) for name, example in cases(file).items()]
            for file in (*LISTS, 'refusals')})


def _whole_answers():
    """The examples that are the answer to a request of their own. Those in the
    other files are parts of the answers to /api/jobs, /api/labs and /templates."""
    return {**cases('answers'), **cases('refusals')}


def _whole_answer(name):
    example = _whole_answers()[name]
    return jsonify(example['answer']), example['status']


def _scope():
    return request.args.get('scope', 'mine')


def _is_about_this_request(example, *, scope=None):
    """Whether `example` answers this method and address. `scope` also compares
    that part of the address."""
    here = f'{request.method} {request.path}'
    for line in example['request']:
        path, _, query = line.partition('?')
        # "<id>" in the address of an example stands for any.
        if (re.fullmatch(re.sub(r'<\w+>', '[^/]+', path), here)
                and scope in (None, parse_qs(query).get('scope', ['mine'])[0])):
            return True
    return False


def _is_for(example, viewer):
    return example['viewer'] in (viewer, 'everyone')


def _not_for_you(name, whom):
    return jsonify({'success': False, 'error': f'The example "{name}" is for {whom}.'}), 403


def _answer(names, viewer):
    if _scope() == 'all' and viewer != 'staff':
        return _whole_answer('staff_only')
    for name in names:
        # A name can stand in several files.
        found = [cases(file)[name] for file in (*LISTS, 'answers', 'refusals') if name in cases(file)]
        if not found and name != 'all':
            return jsonify({'success': False, 'error': f'There is no example "{name}".'}), 404
        if found and not any(_is_for(example, viewer) for example in found):
            return _not_for_you(name, found[0]['viewer'])

    confirmation = request.form.get('replacement_confirmation')
    for name in names:
        example = _whole_answers().get(name)
        if example is None or not _is_about_this_request(example):
            continue
        if not _is_about_this_request(example, scope=_scope()):
            return _not_for_you(name, 'the other scope')
        if confirmation is None or 'replacement_confirmation' not in example['answer']:
            return _whole_answer(name)
    if confirmation is not None:
        offers = {example['answer'].get('replacement_confirmation')
                  for example in cases('refusals').values()}
        return (_begin('replacement') if confirmation in offers
                else _whole_answer('replacement_changed'))

    if request.method == 'GET':
        return _list(names, viewer)
    for name, sequence in cases('sequences').items():
        if (sequence['viewer'] == viewer and 'refusal' not in sequence
                and _is_about_this_request(cases('answers')[sequence['answer']])):
            return _begin(name)
    for name, example in cases('answers').items():
        if _is_about_this_request(example) and _is_for(example, viewer):
            return _whole_answer(name)
    # Only its refusals have examples: the portal answers, with the seeded data.
    return None


def _begin(sequence):
    """Accept a change. From now on the lists show what becomes of it."""
    session['preview_sequence'] = [sequence, time.time()]
    return _whole_answer(cases('sequences')[sequence]['answer'])


def _frame():
    """What the lists show at this moment, or None before the first change."""
    name, began = session.get('preview_sequence', (None, 0))
    if name is None:
        return None
    return [frame for frame in cases('sequences')[name]['then']
            if frame['after'] <= time.time() - began][-1]


def _list(names, viewer):
    """The answer to GET /api/jobs, /api/labs or /templates."""
    if request.path == '/templates':
        offers = cases('templates')
        return jsonify(offers[next((name for name in names if name in offers), viewer)]['answer'])

    scope, frame = _scope(), _frame()
    is_staff = viewer == 'staff'
    if request.path == '/api/labs':
        default = ([name for name, example in cases('labs').items() if example['scope'] == 'all']
                   if scope == 'all' else frame['labs'] if frame
                   else STAFF_LABS if is_staff else STUDENT_LABS)
        # Staff get other facts about a lab in each of the two lists.
        return _examples('labs', 'lab', names, default, viewer, (scope,))

    default = (frame['jobs'] if frame else ALL_JOBS if scope == 'all'
               else STAFF_JOBS if is_staff else STUDENT_JOBS)
    answer = _examples('jobs', 'job', names, default, viewer, {scope, 'mine'})
    if scope == 'all' and isinstance(answer, dict):
        answer['unsettled'] = _examples('unsettled', 'unsettled', names, UNSETTLED, viewer)['unsettled']
    return answer


def _examples(file, part, names, default, viewer, scopes=()):
    examples = {name: example for name, example in cases(file).items() if _is_for(example, viewer)}
    fitting = [name for name, example in examples.items() if not scopes or example['scope'] in scopes]
    if 'all' in names:
        picked = fitting
    else:
        picked = [name for name in names if name in examples] if names else default
        for name in picked:
            if name not in fitting:
                return _not_for_you(name, f"scope={examples[name]['scope']}")
    return {'success': True, file: [examples[name][part] for name in picked]}


def _page_for(file, example):
    """The page on which an example can be seen."""
    if file == 'unsettled' or example.get('scope') == 'all':
        return '/machines'
    if file == 'templates':
        return '/launch'
    if file == 'refusals':
        line = example['request'][0]
        if '/admin/' in line:
            return '/machines'
        return '/launch' if line in ('POST /create', 'GET /templates') else '/labs'
    return '/labs'
