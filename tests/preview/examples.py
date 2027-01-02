"""Answers of the preview that come from tests/fixtures/lab_api.

The pages for launching and watching labs ask for /api/jobs, /api/labs and
/templates, and send launches, destroys and extensions. The preview answers
with examples:

- always, while the portal itself has no /api/labs;
- for a page whose address names examples, also afterwards: /labs?case=failed
  shows the example "failed" and nothing else. Several names stand with commas
  between them, and "all" means every example the account may see. An example
  of a refusal is the answer to what it refuses: open /launch?case=just_started
  and press Launch.

/preview/cases lists all examples with a link to each.
"""

import re
from urllib.parse import parse_qs, urlsplit

from flask import jsonify, request

from app.auth import get_authenticated_user
from app.page_context import render_page
from app.routes.pages import page_login_required
from tests.lab_api import cases

# What somebody sees who names no example. The labs have the same numbers as
# the machines that scenarios/seed.py puts into the database.
STUDENT_JOBS = ('running_ordered', 'failed')
STUDENT_LABS = ('up', 'ends_soon', 'recon', 'group_through', 'staff_managed', 'long_name',
                'hostile_name')
STAFF_JOBS = ('staff_bulk_running', 'staff_failed')
STAFF_LABS = ('launched_by_staff',)
ALL_JOBS = ('staff_running', 'staff_unconfirmed', 'staff_bulk_running', 'staff_failed')
UNSETTLED = ('after_restart', 'not_provable', 'hostile_name')

# Files whose examples answer a request of their own. The other three are lists
# that fill the answers to GET /api/jobs, /api/labs and /templates.
WHOLE_ANSWERS = ('refusals', 'answers')


def register(app, preview):
    """Put the examples in front of the routes of the portal."""
    has_own_answers = any(rule.rule == '/api/labs' for rule in app.url_map.iter_rules())

    @app.before_request
    def answer_with_examples():
        if not any(map(_answers_this_request, _whole_answers().values())):
            return None
        names = _names_asked_for()
        if not names and has_own_answers:
            return None
        user = get_authenticated_user()
        if user is None:
            return _whole_answer('signed_out')
        return _answer(names, user.is_admin)

    @preview.route('/preview/cases')
    @page_login_required
    def example_list(user):
        return render_page('cases.html', user, 'labs', files={
            file: [(name, _page_for(file, example), example) for name, example in cases(file).items()]
            for file in ('jobs', 'labs', 'templates', 'unsettled', 'refusals')})


def _whole_answers():
    """The examples that are the answer to a request of their own. Those in the
    other files are parts of the answers to /api/jobs, /api/labs and /templates."""
    return {**cases('answers'), **cases('refusals')}


def _answers_this_request(example):
    here = f'{request.method} {request.path}'
    # "<id>" in the address of an example stands for any.
    return any(re.fullmatch(re.sub(r'<\w+>', '[^/]+', line.partition('?')[0]), here)
               for line in example['request'])


def _whole_answer(name):
    example = _whole_answers()[name]
    return jsonify(example['answer']), example['status']


def _names_asked_for():
    """The examples named in the address of the page that sends this request."""
    query = request.args.get('case')
    if query is None:
        page = parse_qs(urlsplit(request.headers.get('Referer', '')).query)
        query = page.get('case', [''])[0]
    return [name for name in query.split(',') if name]


def _answer(names, is_staff):
    whole_answers = _whole_answers()
    known = {'all', *whole_answers}.union(*map(cases, ('jobs', 'labs', 'templates', 'unsettled')))
    unknown = sorted(set(names) - known)
    if unknown:
        return jsonify({'success': False, 'error': f'There is no example {unknown}.'}), 404
    wants_all = request.args.get('scope') == 'all'
    if wants_all and not is_staff:
        return _whole_answer('staff_only')
    for name in names:
        if name in whole_answers and _answers_this_request(whole_answers[name]):
            return _whole_answer(name)

    def chosen(file, part, default, may_see):
        examples = cases(file)
        if 'all' in names:
            picked = [name for name, example in examples.items() if may_see(example)]
        else:
            picked = [name for name in names if name in examples] if names else default
        return [examples[name][part] for name in picked]

    viewer = 'staff' if is_staff else 'student'
    if request.path == '/api/jobs':
        default = ALL_JOBS if wants_all else STAFF_JOBS if is_staff else STUDENT_JOBS
        answer = {'success': True, 'jobs': chosen(
            'jobs', 'job', default, lambda example: example['viewer'] == viewer)}
        if wants_all:
            answer['unsettled'] = chosen('unsettled', 'unsettled', UNSETTLED, lambda example: True)
        return jsonify(answer)
    if request.path == '/api/labs':
        scope = 'all' if wants_all else 'mine'
        default = ([name for name, example in cases('labs').items() if example['scope'] == 'all']
                   if wants_all else STAFF_LABS if is_staff else STUDENT_LABS)
        return jsonify({'success': True, 'labs': chosen(
            'labs', 'lab', default,
            lambda example: (example['viewer'], example['scope']) == (viewer, scope))})
    if request.path == '/templates':
        offers = cases('templates')
        name = next((name for name in names if name in offers), viewer)
        return jsonify(offers[name]['answer'])
    # A change that no example makes fail
    return _whole_answer(next(
        name for name, example in cases('answers').items() if _answers_this_request(example)))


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
