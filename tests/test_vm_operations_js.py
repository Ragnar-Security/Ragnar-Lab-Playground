"""Run the real My Labs script under Node and observe what it posts and shows.

/extend and /destroy can only act on the deployment the browser names, so
the request body is the contract (ops#44). The server also finishes a request
whose connection the browser dropped, so a missing answer must not be shown as
a failure. The harness stubs just enough DOM for static/js/utils.js and
static/js/vm-operations.js, with a clock the tests move by hand.
"""

import json
import shutil
import subprocess
from pathlib import Path

import pytest


ROOT = Path(__file__).resolve().parent.parent

HARNESS = r"""
const fs = require('fs');
const vm = require('vm');
const [utilsPath, opsPath, scenarioJson] = process.argv.slice(1);
const scenario = JSON.parse(scenarioJson);

const unescape = (s) => s.replace(/&quot;/g, '"').replace(/&#39;/g, "'")
  .replace(/&lt;/g, '<').replace(/&gt;/g, '>').replace(/&amp;/g, '&');

// A clock that only an "advance" step moves.
let clock = 0;
let timers = [];
const setTimeout = (fn, ms = 0) => {
  const timer = { at: clock + ms, fn };
  timers.push(timer);
  return timer;
};
const clearTimeout = (timer) => { timers = timers.filter((other) => other !== timer); };
class AbortController {
  signal = { listeners: [] };
  abort() { this.signal.listeners.forEach((fn) => fn()); }
}
const flush = () => new Promise((resolve) => setImmediate(resolve));
async function advance(ms) {
  const end = clock + ms;
  await flush();
  for (;;) {
    timers.sort((a, b) => a.at - b.at);
    if (!timers.length || timers[0].at > end) break;
    const timer = timers.shift();
    clock = timer.at;
    timer.fn();
    await flush();
  }
  clock = end;
}

// Buttons and cards, rebuilt from the markup the script wrote. Writing the
// list again detaches the old ones, as it does in a browser.
let generation = 0;
let cards = null;
function card(html) {
  let notice = null;
  const body = {
    querySelector: () => notice,
    insertAdjacentHTML() { notice = { className: '', textContent: '', setAttribute() {} }; },
  };
  const rendered = generation;
  const self = { querySelector: () => body, notice: () => notice, buttons: [] };
  for (const match of html.matchAll(/<button[^>]*class="[^"]*\b(extend|destroy)-lab-btn\b[^"]*"[^>]*>/g)) {
    const dataset = {};
    for (const attr of match[0].matchAll(/data-([a-z-]+)="([^"]*)"/g)) {
      const key = attr[1].replace(/-([a-z])/g, (_, c) => c.toUpperCase());
      dataset[key] = unescape(attr[2]);
    }
    self.buttons.push({
      kind: match[1], dataset, disabled: false, innerHTML: '', handlers: [],
      get isConnected() { return rendered === generation; },
      closest: () => self,
      addEventListener(type, fn) { if (type === 'click') this.handlers.push(fn); }, focus() {},
    });
  }
  return self;
}
function renderedCards() {
  if (!cards) {
    cards = element('my-labs-content').innerHTML.split('<div class="lab-card mb-4">').slice(1).map(card);
  }
  return cards;
}
const buttons = (kind) => renderedCards().flatMap((c) => c.buttons).filter((b) => b.kind === kind);

const elements = {};
function newElement() {
  return { innerHTML: '', value: '', style: {}, handlers: {}, reset() {},
           addEventListener(type, fn) { this.handlers[type] = fn; }, focus() {},
           querySelector() { return null; } };
}
function element(id) {
  // Only the script creates this one.
  if (id === 'my-labs-notice') return elements[id] || null;
  if (!elements[id]) elements[id] = newElement();
  return elements[id];
}
let listHtml = '';
Object.defineProperty(element('my-labs-content'), 'innerHTML', {
  get: () => listHtml,
  set(html) { listHtml = html; generation += 1; cards = null; },
});
element('my-labs-content').before = (node) => { elements[node.id] = node; };
element('admin-group-mode-fields').style.display = 'none';
element('deployment_group').value = 'homework1';

// An answer is "reject" (the connection dropped), "html" (a proxy's error
// page), "pending" (nothing yet), {after: seconds, answer} (a late one), or
// else the portal's JSON.
function respond(answer, signal) {
  if (answer.after) {
    return new Promise((resolve) => setTimeout(resolve, answer.after * 1000))
      .then(() => respond(answer.answer, signal));
  }
  if (answer === 'reject') return Promise.reject(new TypeError('Load failed'));
  if (answer === 'html') {
    return Promise.resolve({ json: () => Promise.reject(new SyntaxError('Unexpected token <')) });
  }
  if (answer === 'pending') {
    return new Promise((_, reject) => signal?.listeners.push(() => reject(new Error('timed out'))));
  }
  return Promise.resolve({ json: () => Promise.resolve(answer) });
}

// Bootstrap's dialog, without the page behind it.
let question = null;
const bootstrap = { Modal: { getOrCreateInstance: (dialog) => ({
  show() {
    question = { title: element('labQuestionTitle').textContent, text: element('labQuestionText').textContent };
    dialog.handlers['shown.bs.modal']();
  },
  hide() { question = null; dialog.handlers['hidden.bs.modal'](); },
}) } };
const answer = (yes) => (yes ? element('labQuestionYes').handlers.click()
  : bootstrap.Modal.getOrCreateInstance(element('labQuestion')).hide());

const posts = [];
const alerts = [];
let lists = 0;
let listsInFlight = 0;
let mostListsInFlight = 0;
const context = {
  console, setTimeout, clearTimeout, AbortController, setInterval() { return 0; }, clearInterval() {},
  // As in a browser view inside another app.
  confirm: () => false, alert: (text) => alerts.push(text), FormData, URLSearchParams, bootstrap,
  navigator: {},
  Date: class extends Date { static now() { return clock; } },
  AbortSignal: {
    timeout(ms) {
      const signal = { listeners: [] };
      setTimeout(() => signal.listeners.forEach((fn) => fn()), ms);
      return signal;
    },
  },
  document: {
    getElementById: element,
    createElement: newElement,
    addEventListener() {},
    querySelectorAll(selector) {
      const kind = /^\.(extend|destroy)-lab-btn$/.exec(selector);
      return kind ? buttons(kind[1]) : [];
    },
  },
  fetch(url, options = {}) {
    if (url === '/list') {
      const answer = scenario.lists[Math.min(lists, scenario.lists.length - 1)];
      lists += 1;
      mostListsInFlight = Math.max(mostListsInFlight, ++listsInFlight);
      return respond(answer, options.signal).finally(() => { listsInFlight -= 1; });
    }
    posts.push({ url, form: Object.fromEntries(options.body.entries()) });
    return respond(scenario.post, options.signal);
  },
};
context.window = context;
context.deploymentGroupsData = {};
vm.createContext(context);
vm.runInContext(fs.readFileSync(utilsPath, 'utf8'), context);
vm.runInContext(fs.readFileSync(opsPath, 'utf8'), context);

function state() {
  return {
    posts, alerts, lists, mostListsInFlight, question,
    html: listHtml,
    created: element('create-result').innerHTML,
    labsNotice: element('my-labs-notice')?.innerHTML ?? '',
    cards: renderedCards().map((c) => ({
      notice: c.notice()?.textContent ?? '',
      buttons: Object.fromEntries(c.buttons.map(
        (b) => [b.kind, { disabled: b.disabled, label: b.innerHTML }])),
    })),
  };
}

(async () => {
  const snapshots = [];
  vm.runInContext('loadVMList()', context);
  await flush();
  for (const [step, argument, index] of scenario.steps) {
    if (step === 'click') {
      const chosen = index === undefined ? buttons(argument) : [buttons(argument)[index]];
      for (const button of chosen) {
        for (const handler of button.handlers) handler.call(button);
        answer(true);
      }
    } else if (step === 'ask') {
      for (const handler of buttons(argument)[index].handlers) handler.call(buttons(argument)[index]);
    } else if (step === 'answer') {
      answer(argument);
    } else if (step === 'deploy') {
      element('create-form').handlers.submit({ preventDefault() {} });
    } else if (step === 'reload') {
      vm.runInContext('loadVMList()', context);
    } else if (step === 'advance') {
      await advance(argument * 1000);
    } else if (step === 'snapshot') {
      snapshots.push(JSON.parse(JSON.stringify(state())));
    }
    await flush();
  }
  process.stdout.write(JSON.stringify(snapshots.concat(state())));
})();
"""


def _card(scope, *, student_name, group_id=None, vmids=(101,)):
    return {
        'student_name': student_name,
        'created_by_user_id': 1,
        'deployment_groups': [{
            'group_name': 'homework1',
            'deployment_scope': scope,
            'group_id': group_id,
            'vm_count': 1,
            'vmids': list(vmids),
            'time_remaining_seconds': 600,
            'vms': [],
        }],
    }


def _run(lists, *steps, post='pending'):
    """Load My Labs, take `steps`, and return the page at each snapshot and
    at the end. /list gives `lists` in turn and then repeats the last one;
    /extend, /destroy and /create give `post`. "click" also answers the
    question that the button asks with yes; "ask" leaves it open."""
    node = shutil.which('node')
    if node is None:
        pytest.skip('node is required to execute static/js')
    result = subprocess.run(
        [node, '-e', HARNESS,
         str(ROOT / 'static/js/utils.js'),
         str(ROOT / 'static/js/vm-operations.js'),
         json.dumps({'lists': lists, 'post': post, 'steps': steps})],
        capture_output=True, text=True, timeout=30, check=True,
    )
    return json.loads(result.stdout)


def _my_labs(payload):
    """The markup My Labs renders for `payload` and what its buttons post."""
    return _run([payload], ('click', 'extend'), ('click', 'destroy'))[-1]


def _button_posts(payload):
    return _my_labs(payload)['posts']


def _identities(posts, url):
    return [(post['form']['deployment_group'],
             post['form']['student_name'],
             post['form'].get('deployment_scope'),
             post['form'].get('group_id'))
            for post in posts if post['url'] == url]


_PAYLOAD = {'success': True, 'students': [
    _card('individual', student_name='alice'),
    _card('group', student_name='team1', group_id=7),
    _card('group', student_name='team2', group_id=8),
]}


def test_each_extend_button_posts_its_own_deployment():
    posts = _button_posts(_PAYLOAD)

    assert _identities(posts, '/extend') == [
        ('homework1', 'alice', 'individual', ''),
        ('homework1', 'team1', 'group', '7'),
        ('homework1', 'team2', 'group', '8'),
    ]


def test_each_destroy_button_posts_its_own_deployment():
    posts = _button_posts(_PAYLOAD)

    assert _identities(posts, '/destroy') == [
        ('homework1', 'alice', 'individual', ''),
        ('homework1', 'team1', 'group', '7'),
        ('homework1', 'team2', 'group', '8'),
    ]


# Catches an outage that shows only as unknown addresses, which students read
# as a broken lab.
def test_an_unreachable_lab_server_is_named_on_its_cards_only():
    unreachable = _card('individual', student_name='alice')
    unreachable['deployment_groups'][0]['unreachable'] = 'The lab server'

    page = _my_labs({'success': True, 'students': [unreachable]})
    healthy = _my_labs({'success': True, 'students': [_card('individual', student_name='alice')]})

    assert 'The lab server cannot be reached right now' in page['html']
    assert 'homework1' in page['html']
    assert 'cannot be reached' not in healthy['html']


# Catches a staff-managed card still offering Extend and Destroy to a member.
def test_js_hides_buttons_on_read_only_card():
    read_only = _card('group', student_name='team1', group_id=7)
    read_only['deployment_groups'][0]['read_only'] = True
    payload = {'success': True, 'students': [
        read_only,
        _card('group', student_name='team2', group_id=8),
    ]}

    posts = _button_posts(payload)

    for url in ('/extend', '/destroy'):
        assert _identities(posts, url) == [('homework1', 'team2', 'group', '8')]


# The ways a request ends without an answer from the portal.
NO_ANSWER = ['reject', 'html']
REFUSED = {'success': False, 'error': 'the portal said no'}
NO_LABS = {'success': True, 'students': []}


def _labs(*cards):
    return {'success': True, 'students': list(cards)}


TEAM = _card('group', student_name='team1', group_id=7)
OWN = _card('individual', student_name='alice')


CHECKING = 'Connection lost. Checking whether the lab was destroyed...'


@pytest.mark.parametrize('drop', NO_ANSWER)
def test_a_lost_destroy_answer_is_followed_until_the_lab_is_gone(drop):
    waiting, twice_missed, done = _run(
        [_labs(TEAM), _labs(TEAM), NO_LABS],
        ('click', 'destroy', 0), ('advance', 6), ('snapshot',),
        ('advance', 10), ('snapshot',),
        ('advance', 600), post=drop)

    assert waiting['cards'][0]['notice'] == CHECKING
    assert waiting['cards'][0]['buttons']['destroy']['disabled']
    assert 'No active labs' not in twice_missed['html']
    assert 'No active labs' in done['html']
    assert 'The lab <strong>homework1</strong> is no longer listed.' in done['labsNotice']
    assert done['alerts'] == []
    assert len(done['posts']) == 1
    # First load, one check that lists it, three that do not, the refresh.
    assert done['lists'] == 6


# The server leaves a machine out of /list the first time it misses it.
def test_one_answer_without_the_lab_does_not_count_as_gone():
    missed, end = _run(
        [_labs(TEAM), NO_LABS, _labs(TEAM)],
        ('click', 'destroy', 0), ('advance', 6), ('snapshot',),
        ('advance', 250), post='reject')

    assert 'No active labs' not in missed['html']
    assert missed['cards'][0]['notice'] == CHECKING
    assert end['cards'][0]['notice'] == (
        'Connection lost. The lab is still listed, so you can try Destroy again.')
    assert not end['cards'][0]['buttons']['destroy']['disabled']
    assert end['labsNotice'] == ''


@pytest.mark.parametrize('card', [OWN, TEAM], ids=['individual', 'group'])
def test_a_lab_that_stays_listed_gets_its_destroy_button_back(card):
    waiting, after, later = _run(
        [_labs(card)],
        ('click', 'destroy', 0), ('advance', 170), ('snapshot',),
        ('advance', 30), ('snapshot',),
        ('advance', 600), post='reject')

    assert waiting['cards'][0]['buttons']['destroy']['disabled']
    assert after['cards'][0]['notice'] == (
        'Connection lost. The lab is still listed, so you can try Destroy again.')
    assert not after['cards'][0]['buttons']['destroy']['disabled']
    assert after['cards'][0]['buttons']['destroy']['label'].endswith(' Destroy')
    assert later['lists'] == after['lists']
    assert later['alerts'] == []
    assert len(later['posts']) == 1


@pytest.mark.parametrize('answer', ['reject', 'html', 'pending', REFUSED],
                         ids=['reject', 'html', 'pending', 'refused'])
def test_a_list_that_cannot_be_read_never_counts_as_destroyed(answer):
    end, = _run([_labs(TEAM), answer],
                ('click', 'destroy', 0), ('advance', 250), post='reject')

    assert end['cards'][0]['notice'] == (
        'Connection lost. Could not confirm that the lab was destroyed. '
        'Reload My Labs to see, or try Destroy again.')
    assert not end['cards'][0]['buttons']['destroy']['disabled']
    assert 'homework1' in end['html']
    assert end['alerts'] == []
    assert end['mostListsInFlight'] == 1


def test_a_failed_check_neither_counts_nor_starts_the_count_again():
    end, = _run([_labs(TEAM), NO_LABS, 'reject', NO_LABS, 'html', NO_LABS],
                ('click', 'destroy', 0), ('advance', 26), post='reject')

    assert 'No active labs' in end['html']
    assert 'is no longer listed' in end['labsNotice']


# Each of these shares the lab's name; none of them is the lab being destroyed.
@pytest.mark.parametrize('namesake', [
    _card('individual', student_name='team1'),
    _card('group', student_name='team1', group_id=8),
    _card('group', student_name='team2', group_id=7),
], ids=['scope', 'group-id', 'student'])
def test_a_namesake_is_not_mistaken_for_the_destroyed_lab(namesake):
    end, = _run([_labs(TEAM, namesake), _labs(namesake)],
                ('click', 'destroy', 0), ('advance', 16), post='reject')

    # First load, three checks, the refresh.
    assert end['lists'] == 5
    assert end['cards'][0]['notice'] == ''
    assert not end['cards'][0]['buttons']['destroy']['disabled']


# A redrawn card that offered Destroy again could send a second request while
# the first one may still be running.
def test_a_pending_check_survives_a_reload_of_the_list():
    reloaded, end = _run(
        [_labs(TEAM)],
        ('click', 'destroy', 0), ('advance', 6), ('reload',), ('snapshot',),
        ('advance', 600), post='reject')

    assert reloaded['cards'][0]['notice'] == CHECKING
    assert reloaded['cards'][0]['buttons']['destroy']['disabled']
    assert end['cards'][0]['notice'] == (
        'Connection lost. The lab is still listed, so you can try Destroy again.')
    assert not end['cards'][0]['buttons']['destroy']['disabled']


def test_a_reload_without_the_lab_does_not_show_an_empty_list_early():
    reloaded, end = _run(
        [_labs(TEAM), NO_LABS],
        ('click', 'destroy', 0), ('reload',), ('snapshot',),
        ('advance', 16), post='reject')

    assert 'No active labs' not in reloaded['html']
    assert CHECKING in reloaded['html']
    assert 'No active labs' in end['html']


def test_one_lab_going_leaves_the_check_of_another_running():
    end, = _run(
        [_labs(OWN, TEAM), _labs(TEAM)],
        ('click', 'destroy', 0), ('click', 'destroy', 1), ('advance', 16),
        post='reject')

    assert 'is no longer listed' in end['labsNotice']
    assert [card['notice'] for card in end['cards']] == [CHECKING]
    assert end['cards'][0]['buttons']['destroy']['disabled']


@pytest.mark.parametrize('late', [_labs(TEAM), 'reject'], ids=['result', 'error'])
def test_an_older_list_answer_does_not_replace_a_newer_one(late):
    end, = _run([{'after': 10, 'answer': late}, NO_LABS],
                ('reload',), ('advance', 20))

    assert 'No active labs' in end['html']


@pytest.mark.parametrize('kind, label', [('destroy', 'Destroy Lab'), ('extend', 'Extend Time')])
def test_only_an_answer_from_the_portal_is_shown_as_an_error(kind, label):
    refused, = _run([_labs(TEAM)], ('click', kind, 0), ('advance', 600), post=REFUSED)
    dropped, = _run([_labs(TEAM)], ('click', kind, 0), ('advance', 600), post='reject')

    assert refused['cards'][0]['notice'] == 'Error: the portal said no'
    assert not refused['cards'][0]['buttons'][kind]['disabled']
    assert refused['cards'][0]['buttons'][kind]['label'].endswith(label)
    assert refused['lists'] == 1
    assert refused['alerts'] == dropped['alerts'] == []


# Catches an answer acting on another lab than the question named, after the
# list was drawn again with the labs in another order.
@pytest.mark.parametrize('kind, title', [
    ('destroy', 'Destroy homework1 (team1)?'), ('extend', 'Extend homework1 (team1)?')])
def test_the_answer_is_for_the_lab_the_question_named(kind, title):
    asked, sent, refused = _run(
        [_labs(TEAM, OWN), _labs(OWN, TEAM)],
        ('ask', kind, 0), ('snapshot',), ('reload',),
        ('answer', True), ('snapshot',), ('advance', 1), post={'after': 1, 'answer': REFUSED})

    assert asked['question']['title'] == title and asked['posts'] == []
    assert _identities(sent['posts'], f'/{kind}') == [('homework1', 'team1', 'group', '7')]
    assert [card['buttons'][kind]['disabled'] for card in sent['cards']] == [False, True]
    assert [card['notice'] for card in refused['cards']] == ['', 'Error: the portal said no']


# Catches the answer going to a lab that a group member launched under the same
# name while the question was open.
@pytest.mark.parametrize('kind', ['destroy', 'extend'])
def test_the_answer_names_the_machines_it_was_asked_for(kind):
    def lab(*vmids):
        return _labs(_card('group', student_name='team1', group_id=7, vmids=vmids))

    end, = _run([lab(101, 102), lab(103, 104)],
                ('ask', kind, 0), ('reload',), ('answer', True))

    assert [post['form']['vmids'] for post in end['posts']] == ['101,102']


# Catches a list drawn again before the answer offering the button once more.
@pytest.mark.parametrize('kind', ['destroy', 'extend'])
@pytest.mark.parametrize('answer', [{'success': True}, REFUSED], ids=['done', 'refused'])
def test_a_waiting_request_survives_a_reload_of_the_list(kind, answer):
    waiting, answered, end = _run(
        [_labs(OWN, TEAM)],
        ('click', kind, 1), ('reload',), ('snapshot',), ('advance', 10.5), ('reload',),
        ('snapshot',), ('advance', 5), post={'after': 10, 'answer': answer})

    def held(page):
        return [card['buttons'][kind]['disabled'] for card in page['cards']]
    assert held(waiting) == [False, True]
    assert 'ing...' in waiting['cards'][1]['buttons'][kind]['label']
    assert held(answered) == [False, answer is not REFUSED]
    assert held(end) == [False, False]
    assert len(end['posts']) == 1


# Catches a request that never gets an answer holding the button for ever, and a
# limit that cuts off a Destroy of normal length.
@pytest.mark.parametrize('kind, limit, notice', [
    ('destroy', 300, CHECKING),
    ('extend', 60, 'Connection lost while extending. Check the remaining time below.')])
def test_a_request_without_any_answer_ends_as_a_lost_one(kind, limit, notice):
    waiting, lost, end = _run(
        [_labs(TEAM)],
        ('click', kind, 0), ('advance', limit - 1), ('snapshot',),
        ('advance', 2), ('snapshot',), ('advance', 600), post='pending')

    assert waiting['cards'][0]['notice'] == waiting['labsNotice'] == ''
    assert waiting['cards'][0]['buttons'][kind]['disabled']
    assert notice in lost['cards'][0]['notice'] + lost['labsNotice']
    assert not end['cards'][0]['buttons'][kind]['disabled']
    assert len(end['posts']) == 1


def test_a_slow_destroy_still_gets_its_answer():
    end, = _run([_labs(TEAM), NO_LABS], ('click', 'destroy', 0), ('advance', 600),
                post={'after': 180, 'answer': {'success': True}})

    assert 'No active labs' in end['html'] and end['labsNotice'] == ''
    assert end['lists'] == 2 and len(end['posts']) == 1


@pytest.mark.parametrize('kind', ['destroy', 'extend'])
def test_no_and_a_second_yes_send_nothing(kind):
    declined, = _run([_labs(TEAM)], ('ask', kind, 0), ('answer', False), ('answer', True))
    twice, = _run([_labs(TEAM)], ('ask', kind, 0), ('answer', True), ('answer', True))

    assert declined['posts'] == [] and declined['question'] is None
    assert len(twice['posts']) == 1


@pytest.mark.parametrize('drop', NO_ANSWER)
def test_a_lost_extend_answer_reloads_the_list(drop):
    end, = _run([_labs(TEAM)],
                ('click', 'extend', 0), ('advance', 600), post=drop)

    assert 'Connection lost while extending. Check the remaining time below.' in end['labsNotice']
    assert end['lists'] == 2
    assert end['alerts'] == []
    assert len(end['posts']) == 1


# What /create answers for a lab that runs already names no machine role.
def test_launching_a_running_lab_shows_what_the_portal_says():
    end, = _run([NO_LABS], ('deploy',), post={
        'success': True, 'already_deployed': True, 'deployment_group': 'homework1',
        'message': "Deployment 'homework1' <is> in place", 'vm_count': 1,
        'vms': [{'vm_name': 'student-alice-box', 'vm_id': 101, 'node': 'n', 'vm_type': 'qemu'}]})

    assert 'Deployment &#39;homework1&#39; &lt;is&gt; in place' in end['created']
    assert 'Created' not in end['created'] and 'Connection lost' not in end['created']


@pytest.mark.parametrize('drop', NO_ANSWER)
def test_a_lost_create_answer_claims_no_failure_and_sends_nothing_again(drop):
    refused, = _run([NO_LABS], ('deploy',), post=REFUSED)
    dropped, = _run([NO_LABS], ('deploy',), ('advance', 600), post=drop)

    assert '<strong>Error:</strong> the portal said no' in refused['created']
    assert 'Your lab may still be starting. Check <strong>My Labs</strong>' in dropped['created']
    assert 'Error' not in dropped['created']
    assert [post['url'] for post in dropped['posts']] == ['/create']
