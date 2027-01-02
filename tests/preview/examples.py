"""States that are hard to reach, shown in the preview with the examples in
tests/fixtures/lab_api.

The preview is the portal itself: a launch or a destroy really runs there, on
pretend servers. A page whose address names examples shows those instead:
/labs?case=failed shows the example "failed" and nothing else. Several names
stand with commas between them, and "all" means every example the account may
see. A terminal is shown as it is at one moment of its story: "story.3" is its
third moment, and "story" the last one. An example of a refusal is the answer to what it refuses: open
/launch?case=just_started and press Launch. Nothing else can be changed on such a
page.

Nobody gets an example that is for another account, or for the list of all labs
when they ask for their own. /preview/cases lists all examples with a link to
each.
"""

import re
from urllib.parse import parse_qs, urlsplit

from flask import jsonify, request

from app.auth import get_authenticated_user
from app.page_context import render_page
from app.routes.pages import page_login_required
from tests.lab_api import cases
from tests.terminals import boxes_of, only_new

# These pages have examples of their own, which scenarios/ brings.
OTHER_PAGES = re.compile(r'/people|/groups|/access|/settings')
FILES = ('jobs', 'labs', 'terminals', 'templates', 'unsettled', 'refusals')


def register(app, preview):
    """Put the examples in front of the routes of the portal."""
    @app.before_request
    def answer_with_examples():
        page = urlsplit(request.headers.get('Referer', ''))
        names = [name for name in parse_qs(page.query).get('case', [''])[0].split(',') if name]
        if not names or OTHER_PAGES.fullmatch(page.path) or not any(
                map(_is_about_this_request, cases('refusals').values())):
            return None
        user = get_authenticated_user()
        if user is None:
            return None
        return _answer(names, 'staff' if user.is_admin else 'student')

    @preview.route('/preview/cases')
    @page_login_required
    def example_list(user):
        return render_page('cases.html', user, 'labs', files={
            file: [(name, _page_for(file, example), example) for name, example in cases(file).items()]
            for file in FILES})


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


def _refuse(text, status):
    return jsonify({'success': False, 'error': text}), status


def _not_for_you(name, whom):
    return _refuse(f'The example "{name}" is for {whom}.', 403)


def _answer(names, viewer):
    if _scope() == 'all' and viewer != 'staff':
        return None  # The portal refuses it.
    for name in names:
        # A name can stand in several files.
        found = [cases(file)[name] for file in FILES if name in cases(file)] + _moments([name])
        if not found and name != 'all':
            return _refuse(f'There is no example "{name}".', 404)
        if found and not any(_is_for(example, viewer) for example in found):
            return _not_for_you(name, found[0]['viewer'])

    for name in names:
        example = cases('refusals').get(name)
        if example is None or not _is_about_this_request(example):
            continue
        if not _is_about_this_request(example, scope=_scope()):
            return _not_for_you(name, 'the other scope')
        # The example of an offer ends with the question.
        if 'replacement_confirmation' not in request.form:
            return jsonify(example['answer']), example['status']
    if request.method == 'GET':
        return _list(names, viewer)
    return _refuse('This is an example. Nothing was changed.', 409)


def _list(names, viewer):
    """The answer to GET /api/jobs, /api/labs or /templates."""
    if request.path == '/templates':
        # Most examples are not about the labs on offer, so the portal answers.
        offer = next((cases('templates')[name] for name in names if name in cases('templates')), None)
        return offer and jsonify(offer['answer'])
    if request.path == '/api/labs':
        # Staff get other facts about a lab in each of the two lists.
        return _examples('labs', 'lab', names, viewer, (_scope(),))
    answer = _examples('jobs', 'job', names, viewer, {_scope(), 'mine'})
    if isinstance(answer, dict):
        answer['terminals'] = _terminals(names, viewer, answer['jobs'])
    if _scope() == 'all' and isinstance(answer, dict):
        answer['unsettled'] = _examples('unsettled', 'unsettled', names, viewer)['unsettled']
    return answer


def _moments(names):
    """The examples of terminals that are named, each with its one `terminal`."""
    found = []
    for name in names:
        story, _, number = name.partition('.')
        example = cases('terminals').get(story)
        if example and (not number or number.isdecimal() and 0 < int(number) <= len(example['snapshots'])):
            found.append({**example, 'terminal': example['snapshots'][int(number or 0) - 1]})
    return found


def _terminals(names, viewer, jobs):
    if 'all' in names:
        names = list(cases('terminals'))
    told = [example['terminal'] for example in _moments(names)
            if _is_for(example, viewer) and example['scope'] in (_scope(), 'mine')]
    known = {terminal['id'] for terminal in told}
    return only_new(told + [box for box in boxes_of(jobs) if box['id'] not in known],
                    request.args.getlist('after'))


def _examples(file, part, names, viewer, scopes=()):
    examples = {name: example for name, example in cases(file).items() if _is_for(example, viewer)}
    fitting = [name for name, example in examples.items() if not scopes or example['scope'] in scopes]
    picked = fitting if 'all' in names else [name for name in names if name in examples]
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
