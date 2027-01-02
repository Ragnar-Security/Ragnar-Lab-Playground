"""The shared scripts of the pages, run in Node: escaping, addresses, tables,
times, copying, keys, how a request can end, and the life of a dialog."""

import json
import shutil
import subprocess
from pathlib import Path

import pytest

CORE = Path(__file__).resolve().parent.parent / 'static' / 'js' / 'core'
HOSTILE = """<img src=x onerror='alert("1")'>&"""
ESCAPED = '&lt;img src=x onerror=&#39;alert(&quot;1&quot;)&#39;&gt;&amp;'


def _run(body, **values):
    """Run the body of an async function in Node. It sees the shared modules,
    and `input`; returns what it returns."""
    node = shutil.which('node')
    if node is None:
        pytest.skip('node is required to execute static/js')
    script = f"""
      const load = (name) => import({json.dumps(CORE.as_uri() + '/')} + name + '.js');
      const dom = await load('dom'), ui = await load('ui'), api = await load('api');
      const keys = await load('keys');
      const settle = async () => {{ for (let i = 0; i < 20; i++) await null; }};
      const input = {json.dumps(values)};
      const result = await (async () => {{ {body} }})();
      process.stdout.write(JSON.stringify(result));"""
    done = subprocess.run([node, '--input-type=module', '-e', script], capture_output=True,
                          text=True, encoding='utf-8', timeout=30)
    assert done.returncode == 0, done.stderr
    return json.loads(done.stdout)


# ---- Escaping ----------------------------------------------------------------

def test_values_are_escaped_in_text_and_attributes():
    assert _run('return String(dom.html`<b title="${input.name}">${input.name}</b>`)',
                name=HOSTILE) == f'<b title="{ESCAPED}">{ESCAPED}</b>'


def test_lists_are_joined_and_markup_is_not_escaped_twice():
    markup = _run("""
      const items = input.names.map((name) => dom.html`<li>${name}</li>`);
      return String(dom.html`<ul>${items}</ul>${input.names}`)""", names=['a & b', HOSTILE])
    assert markup == f'<ul><li>a &amp; b</li><li>{ESCAPED}</li></ul>a &amp; b{ESCAPED}'


def test_nothing_prints_nothing_but_zero_is_a_number():
    assert _run('return String(dom.html`[${null}${undefined}${false}${0}]`)') == '[0]'


# Catches an answer of the portal that passes for finished markup.
def test_an_object_from_json_is_not_markup():
    for value in ({'text': '<b>'}, {'toString': '<b>'}, ['<b>']):
        outcome = _run("""
          try { return String(dom.html`${input.value}`); } catch { return 'refused'; }""", value=value)
        assert '<b>' not in outcome


def test_only_markup_reaches_the_page():
    assert _run("""
      const element = {};
      dom.render(element, dom.html`<b>${input.name}</b>`);
      let refused = false;
      try { dom.render(element, '<i>plain string</i>'); } catch { refused = true; }
      return [element.innerHTML, refused]""", name=HOSTILE) == [f'<b>{ESCAPED}</b>', True]


# Catches a way around the escaping, which a page would sooner or later use.
def test_nothing_else_makes_markup():
    assert _run('return Object.keys(dom).sort()') == ['externalUrl', 'html', 'render', 'sitePath']


# ---- Addresses ---------------------------------------------------------------

def _addresses(helper, *values):
    return _run(f'return input.values.map(dom.{helper})', values=values)


def test_a_path_of_this_site_is_kept():
    paths = ['/', '/labs', '/launch?a=1#lab=x', '/koth/../labs']
    assert _addresses('sitePath', *paths) == ['/', '/labs', '/launch?a=1#lab=x', '/labs']


def test_a_path_that_leaves_this_site_is_not():
    assert _addresses('sitePath', '//evil.example', '/\\evil.example', '/\t/evil.example', 'labs',
                      'https://evil.example/labs', 'javascript:alert(1)', '', None, 7,
                      'http://this-site.invalid/labs') == [None] * 10


def test_an_external_address_is_http_or_https():
    assert _addresses('externalUrl', 'https://vpn.example.edu/guide?a=1', 'http://10.0.0.1') == [
        'https://vpn.example.edu/guide?a=1', 'http://10.0.0.1/']
    assert _addresses('externalUrl', 'javascript:alert(1)', ' JavaScript:alert(1)', 'data:text/html,x',
                      '/labs', '//evil.example', 'https://bank.example@evil.example', '', None,
                      'file:///etc/passwd') == [None] * 9


# ---- Tables and times --------------------------------------------------------

def test_a_table_names_every_value_and_escapes_it():
    markup = _run("""
      return String(ui.table({
        label: input.name, rows: [{ name: input.name }],
        columns: [
          { head: 'host', cell: (row) => row.name },
          { head: 'place', cell: () => 'here', class: 'soft', wide: true },
          { head: 'actions', cell: () => ui.copyButton(input.name), class: 'row-actions' },
        ],
      }))""", name=HOSTILE)
    assert '<img' not in markup
    # label, value, and the copy button: its text and its name
    assert markup.count(ESCAPED) == 4
    for head in ('host', 'place', 'actions'):
        assert f'data-label="{head}"' in markup
    assert 'class="soft only-wide" data-label="place"' in markup


# patch() keeps an element for the key it had, so a ticked box or the focus
# stays with its row when rows come and go.
def test_rows_of_a_table_can_carry_a_key():
    call = """return String(ui.table({ label: 'l', rows: [{ id: 7 }, { id: input.name }], %s
                                       columns: [{ head: 'h', cell: (row) => 'x' }] }))"""
    markup = _run(call % 'rowKey: (row) => row.id,', name=HOSTILE)
    assert '<tr role="row" class="" data-key="7">' in markup
    assert f'data-key="{ESCAPED}"' in markup
    assert 'data-key' not in _run(call % '', name=HOSTILE)


def test_a_table_without_rows_says_so():
    assert _run("return String(ui.table({ label: 'labs', columns: [], rows: [], empty: 'No labs.' }))"
                ) == '<p class="panel__body prose">No labs.</p>'


# Catches a column of buttons that a screen reader reads as "manage, manage".
def test_a_row_button_says_which_row_it_is_for():
    markup = _run("return String(ui.rowButton('manage', input.name, { action: 'manage', 'lab-id': 7 }))",
                  name=HOSTILE)
    assert f'aria-label="manage {ESCAPED}" data-action="manage" data-lab-id="7">manage</button>' in markup
    assert 'aria-label="copy ssh a@b"' in _run("return String(ui.copyButton('ssh a@b'))")


def test_a_row_button_that_opens_a_dialog_says_so():
    assert 'type="button" aria-label="manage a" aria-haspopup="dialog" data-id="1">' in _run(
        "return String(ui.rowButton('manage', 'a', { id: 1 }, { opensDialog: true }))")
    assert 'aria-haspopup' not in _run("return String(ui.rowButton('manage', 'a'))")


def test_names_of_attributes_never_come_from_data():
    assert _run("""
      const refused = [];
      for (const name of ['x onclick', 'onclick="', 'A']) {
        try { ui.rowButton('x', 'y', { [name]: 1 }); } catch { refused.push(name); }
      }
      const dialog = await load('dialog');
      for (const name of ['onfocus', 'style', 'formaction', 'class']) {
        try { dialog.formFields([{ name: 'n', label: 'l', attributes: { [name]: 'x' } }]); }
        catch { refused.push(name); }
      }
      return [refused.length, String(dialog.formFields([
        { name: 'n', label: 'l', attributes: { min: 1, autocomplete: 'off' } }])).includes('min="1" ')]"""
                ) == [7, True]


def test_durations():
    assert _run("""return [14261, 59.9, 0, -5, 186_461].map((s) => ui.duration(s))
      .concat(ui.duration(2530, { short: true }), ui.duration(186_461, { short: true }))""") == [
        '03:57:41', '00:00:59', '00:00:00', '00:00:00', '2d 03:47:41', '00:42', '2d 03:47']


# Catches a corrected time that goes on from the old number, and a page that is
# written to every second although nothing changes.
def test_a_running_time_follows_a_correction_and_writes_only_changes():
    assert _run("""
      let now = 1_000_000, text = '', writes = 0;
      Date.now = () => now;
      const timer = {
        dataset: { secondsLeft: '120', short: '' },
        get textContent() { return text; }, set textContent(value) { text = value; writes += 1; },
      };
      globalThis.document = { querySelectorAll: () => [timer] };
      const seen = [];
      const at = (seconds) => { now = 1_000_000 + seconds * 1000; ui.tick(); seen.push(text); };
      at(0); at(1); at(2);
      timer.dataset.secondsLeft = '180';
      at(3); at(4);
      return [seen, writes]""") == [['00:02', '00:01', '00:01', '00:03', '00:02'], 4]


# ---- Copying -----------------------------------------------------------------

# A page with a button that has the focus, without the clipboard of the browser.
COPY_PAGE = """
  const log = [], timers = new Map();
  let nextTimer = 1;
  globalThis.setTimeout = (work) => { timers.set(nextTimer, work); return nextTimer++; };
  globalThis.clearTimeout = (id) => timers.delete(id);
  Object.defineProperty(globalThis, 'navigator', { value: {}, configurable: true });
  const button = { dataset: {}, textContent: 'copy', focus() { log.push('focus back'); } };
  const place = { textContent: '' };
  globalThis.document = {
    activeElement: button, body: { append() { log.push('field added'); } },
    querySelectorAll: () => [], getElementById: () => place,
    createElement: () => ({ select() {}, remove() { log.push('field removed'); } }),
    execCommand() { if (input.fails) throw new Error('blocked'); return true; },
  };
"""


@pytest.mark.parametrize('fails, word', [(False, 'copied'), (True, 'not copied')])
def test_copying_without_the_clipboard_leaves_nothing_behind(fails, word):
    assert _run(COPY_PAGE + """
      await ui.copyText('secret', button);
      return [button.textContent, log]""", fails=fails) == [
        word, ['field added', 'field removed', 'focus back']]


def test_copying_twice_gives_the_button_its_word_back_once():
    assert _run(COPY_PAGE + """
      await ui.copyText('a', button);
      await ui.copyText('a', button);
      const waiting = timers.size;
      for (const work of timers.values()) work();
      return [waiting, button.textContent]""") == [1, 'copy']


# ---- Keys --------------------------------------------------------------------

def _press(*presses):
    """What each key press means. A press is a key, or a dict that also says in
    which element the focus is, whether a dialog is open, and the modifiers."""
    return _run("""
      return input.presses.map(({ inside = 'main', isDialogOpen = false, ...event }) => {
        const target = { closest: (selector) => selector.split(', ').includes(inside) || null };
        return keys.shortcutOf({ target, ...event }, { isDialogOpen });
      })""", presses=[{'key': press} if isinstance(press, str) else press for press in presses])


def test_keys_mean_their_shortcut():
    assert _press('1', '9', '/', 'Enter', {'key': '?', 'shiftKey': True}) == ['1', '9', '/', 'Enter', '?']
    assert _press('0', 'a', 'Escape', 'F1') == [None] * 4


def test_keys_do_nothing_while_somebody_types():
    presses = [{'key': key, 'inside': field}
               for field in ('input', 'select', 'textarea', '[contenteditable]')
               for key in ('1', '/', '?', 'Enter')]
    assert _press(*presses) == [None] * 16


def test_keys_do_nothing_with_a_modifier_or_an_open_dialog():
    states = ('ctrlKey', 'altKey', 'metaKey', 'repeat', 'isComposing', 'defaultPrevented',
              'isDialogOpen')
    assert _press(*({'key': '1', state: True} for state in states)) == [None] * 7


# Catches Enter on a focused "Destroy" that also starts the main action.
def test_enter_on_a_button_or_link_is_left_alone():
    presses = [{'key': 'Enter', 'inside': control} for control in ('a', 'button', 'summary')]
    assert _press(*presses, {'key': '2', 'inside': 'button'}) == [None, None, None, '2']


# ---- Requests ----------------------------------------------------------------

def _request(answer, call="api.post('/create', { lab: 'a' })"):
    """How a request ends when fetch answers with `answer`, a script. `signal`
    there is the one that fetch gets."""
    return _run(f"""
      const went = [], sent = [], returns = [];
      globalThis.window = {{
        location: {{ pathname: '/labs', assign: (to) => went.push(to) }},
        addEventListener: (type, work) => returns.push(work),
      }};
      globalThis.fetch = async (path, options) => {{
        sent.push([path, options]);
        const {{ signal }} = options;
        {answer}
      }};
      const hang = (signal) => new Promise((_, reject) => signal.addEventListener('abort', () => reject(signal.reason)));
      let outcome;
      try {{ outcome = {{ body: await {call} }}; }} catch (error) {{
        const {{ name, message, status, body, lost, unsent }} = error;
        outcome = {{ name, message, status, body, lost, unsent, isCancelled: api.isCancelled(error) }};
      }}
      const [path = null, {{ method = null, body = null, headers = {{}} }} = {{}}] = sent[0] ?? [];
      return {{ ...outcome, went, count: sent.length,
                sent: [method, path, typeof body === 'string' ? body : null, headers['Content-Type'] ?? null] }}""")


def _answer(body, status=200):
    return f'return new Response({json.dumps(body)}, {{ status: {status} }})'


NO_CONTENT = 'return new Response(null, { status: 204 })'
CHANGES = ("api.post('/x', {})", "api.put('/x', {})", "api.patch('/x', {})", "api.del('/x')")


def test_an_answer_is_returned():
    result = _request(_answer('{"success": true, "n": 1}'))
    assert result['body'] == {'success': True, 'n': 1}
    assert result['sent'] == ['POST', '/create', '{"lab":"a"}', 'application/json']
    # Many routes answer without "success".
    assert _request(_answer('{"group": {"id": 7}}', 201))['body'] == {'group': {'id': 7}}


@pytest.mark.parametrize('call', ["api.get('/x')", *CHANGES])
def test_no_content_is_an_answer(call):
    result = _request(NO_CONTENT, call)
    assert 'name' not in result and result['body'] is None


# The portal refuses some requests with status 200, some routes do not write
# "success", and it uses 503 for a refusal.
@pytest.mark.parametrize('body, status', [
    ({'success': False, 'error': 'No room.', 'n': 2}, 200),
    ({'error': 'No room.', 'n': 2}, 409),
    ({'error': 'No room.', 'n': 2}, 503),
    ({'error': 'No room.', 'n': 2}, 500),
])
@pytest.mark.parametrize('call', ["api.get('/x')", CHANGES[0]])
def test_a_refusal_carries_the_words_of_the_portal(call, body, status):
    result = _request(_answer(json.dumps(body), status), call)
    assert result['name'] == 'ApiError'
    assert (result['message'], result['status'], result['lost']) == ('No room.', status, False)
    assert result['body']['n'] == 2


def test_a_refusal_with_a_list_of_errors_is_a_refusal():
    result = _request(_answer('{"errors": ["row 1"], "warnings": []}', 400))
    assert (result['lost'], result['body']['errors']) == (False, ['row 1'])


NOT_THE_PORTAL = [
    "throw new TypeError('Failed to fetch')",
    "return { status: 200, ok: true, text: async () => { throw new TypeError('network error'); } }",
    _answer('', 202),
    _answer('', 502),
    _answer('{"error": "upstream timed out"}', 504),
    _answer('<h1>Service Unavailable</h1>', 503),
    _answer('<h1>Sign in to the guest network</h1>'),
]


# Catches "failed", or "done", on the page although nobody knows.
@pytest.mark.parametrize('answer', [
    *NOT_THE_PORTAL, _answer('null'), _answer('[]'),
    _answer('<h1>Internal Server Error</h1>', 500), _answer('{}', 500),
])
def test_an_unclear_answer_to_a_change_is_lost(answer):
    result = _request(answer)
    assert (result['name'], result['lost'], result['body']) == ('ApiError', True, None)
    assert 'may have worked' in result['message']
    assert result['count'] == 1


@pytest.mark.parametrize('call', CHANGES)
def test_every_kind_of_change_can_be_lost(call):
    assert _request(_answer('', 202), call)['lost'] is True


@pytest.mark.parametrize('answer', NOT_THE_PORTAL)
def test_no_answer_to_a_question_is_lost(answer):
    result = _request(answer, "api.get('/x')")
    assert (result['lost'], result['message']) == (
        True, 'The portal did not answer. Check your connection.')


OFFLINE = "Object.defineProperty(navigator, 'onLine', { value: false, configurable: true });"


# Catches a change that is sent into nowhere, and "the portal" blamed for a cable.
def test_a_device_that_is_offline_says_so_and_sends_nothing():
    for call in CHANGES:
        result = _request(_answer('{}'), f'({OFFLINE[:-1]}, {call})')
        assert (result['count'], result['lost'], result['unsent']) == (0, False, True)
        assert result['message'] == 'This device is offline, so nothing was sent.'
    question = _request(NOT_THE_PORTAL[0], f"({OFFLINE[:-1]}, api.get('/x'))")
    assert (question['lost'], question['message']) == (True, 'This device is offline.')
    # It went offline after the change was sent.
    result = _request(f"{OFFLINE} throw new TypeError('Failed to fetch')")
    assert (result['lost'], result['unsent']) == (True, False)
    assert result['message'] == (
        'This device is offline. What you sent may have arrived: look before you try again.')


# Catches a missing answer that looks like a failure: amber and red are decided here.
def test_only_what_the_portal_says_is_called_an_error():
    assert _run("""
      const { kindOf } = await load('connection');
      const kinds = [{ lost: true }, { unsent: true }, { status: 409 }, { status: 500 }]
        .map((values) => kindOf(new api.ApiError('x', values)));
      const place = {};
      globalThis.document = { getElementById: () => place };
      const shown = ['bad', 'connection', 'warn', 'ok'].map((kind) => {
        ui.notice('text', kind);
        return place.innerHTML.match(/<span class="([a-z]+)">([a-z]+)</).slice(1);
      });
      return [kinds, shown, kindOf(new TypeError('a mistake in a script'))]""") == [
        ['connection', 'connection', 'bad', 'bad'],
        [['bad', 'error'], ['warn', 'connection'], ['warn', 'note'], ['ok', 'done']], 'bad']


def test_the_sentences_for_a_missing_answer():
    assert _run("""
      const words = await load('connection');
      const seen = new Date(2027, 0, 1, 9, 5);
      const said = () => [words.changeUnderCheck('Lab may have started.'), words.listUnderCheck(seen),
        words.listUnderCheck(null)];
      const online = said();
      """ + OFFLINE + """
      return [online, said()]""") == [
        ['The portal did not answer. Lab may have started. This page is checking by itself.',
         'The portal did not answer. What you see was last seen at 09:05. This page is checking by itself.',
         'The portal did not answer. This page is checking by itself.'],
        ['This device is offline. Lab may have started. This page is checking by itself.',
         'This device is offline. What you see was last seen at 09:05. This page is checking by itself.',
         'This device is offline. This page is checking by itself.']]


def test_a_question_that_breaks_the_portal_is_an_error():
    result = _request(_answer('<h1>Internal Server Error</h1>', 500), "api.get('/x')")
    assert (result['lost'], result['message']) == (False, 'The portal answered with an error (500).')


def test_the_page_can_stop_waiting():
    for call in ("api.post('/x', {}, { timeout: 20 })", "api.get('/x', { timeout: 20 })"):
        result = _request('return hang(signal)', call)
        assert (result['lost'], result['isCancelled'], result['count']) == (True, False, 1)


# Catches "no answer" on the page because the person has switched tabs.
def test_a_cancelled_question_is_neither_an_error_nor_lost():
    for call in ("(setTimeout(() => stop.abort(), 20), api.get('/x', { signal: stop.signal }))",
                 "api.get('/x', { signal: AbortSignal.abort() })"):
        result = _request('if (signal.aborted) throw signal.reason; return hang(signal)',
                          call.replace('stop.signal', '(globalThis.stop = new AbortController()).signal'))
        assert (result['name'], result['isCancelled']) == ('AbortError', True)
        assert 'lost' not in result


SIGNED_OUT = _answer('{"success": false, "error": "Authentication required"}', 401)


def test_an_ended_session_leads_to_the_form_once():
    both = "Promise.allSettled([api.get('/a'), api.post('/b', {}), api.get('/c')])"
    result = _request(SIGNED_OUT, both)
    assert (result['count'], result['went']) == (3, ['/?next=%2Flabs'])


def test_a_page_that_comes_back_can_lead_to_the_form_again():
    twice = """(async () => {
      await api.get('/a').catch(() => {});
      returns.forEach((work) => work());
      await api.get('/a').catch(() => {});
    })()"""
    assert len(_request(SIGNED_OUT, twice)['went']) == 2


def test_public_pages_stay_when_nobody_is_signed_in():
    for call in ("api.get('/a', { signIn: false })", "api.post('/a', {}, { signIn: false })"):
        result = _request(SIGNED_OUT, call)
        assert (result['went'], result['status'], result['lost']) == ([], 401, False)
        assert result['message'] == 'Authentication required'


# ---- Dialogs -----------------------------------------------------------------

# Just enough of a page for one dialog. `press` submits its form, as a click or
# the Enter key would; a real browser does the rest (focus, Escape).
DIALOG_PAGE = """
  const part = () => ({
    innerHTML: '', textContent: '', disabled: false, listeners: {}, attributes: {}, isRemoved: false,
    addEventListener(type, work) { this.listeners[type] = work; },
    setAttribute(name, value) { this.attributes[name] = value; },
    focus() {}, remove() { this.isRemoved = true; },
  });
  const parts = {
    form: Object.assign(part(), { elements: [{ name: 'name', type: 'text', value: 'a' }] }),
    cancel: part(), submit: part(), body: part(), error: part(),
  };
  const element = Object.assign(part(), {
    open: false, querySelector: (selector) => selector.includes('announce') ? part()
      : parts[Object.keys(parts).find((name) => selector.includes(name))],
    append() {}, showModal() { this.open = true; },
    replaceChildren() { for (const one of Object.values(parts)) one.innerHTML = ''; },
    close() { if (this.open) { this.open = false; this.listeners.close(); } },
  });
  globalThis.document = {
    createElement: (name) => (name === 'dialog' ? element : part()), body: { append() {} },
    querySelectorAll: () => [element], getElementById: part,
  };
  const { openDialog, confirmDialog } = await load('dialog');
  const press = () => parts.form.listeners.submit({ preventDefault() {} });
  const lost = () => { throw new api.ApiError('not confirmed', { lost: true }); };
  const state = () => ({ open: element.open, canSend: !parts.submit.disabled && !parts.submit.isRemoved,
                         canCancel: !parts.cancel.disabled, error: parts.error.innerHTML });
"""


def _dialog(body):
    return _run(DIALOG_PAGE + body)


def test_a_dialog_sends_once_however_often_it_is_submitted():
    assert _dialog("""
      let finish, count = 0;
      const result = openDialog({ title: 't', action: 'Save', body: dom.html``,
        send: () => { count += 1; return new Promise((resolve) => { finish = resolve; }); } });
      press(); press(); await settle(); press();
      const during = state();
      const busy = parts.form.attributes['aria-busy'];
      finish({ id: 7 });
      return [count, during.canSend, during.canCancel, busy, await result]""") == [
        1, False, False, 'true', {'values': {'name': 'a'}, 'answer': {'id': 7}, 'lost': False}]


def test_a_refused_dialog_stays_and_can_be_sent_again():
    first, second = _dialog("""
      let isFree = false;
      const result = openDialog({ title: 't', action: 'Save', body: dom.html``,
        send: () => { if (!isFree) throw new Error(input.message ?? 'Taken <b>'); } });
      await press();
      const refused = state();
      isFree = true;
      await press();
      return [refused, await result]""")
    assert first['open'] and first['canSend'] and 'Taken &lt;b&gt;' in first['error']
    assert second['lost'] is False


# Catches a second launch or a second game, sent because the first answer got lost.
def test_a_lost_answer_keeps_the_button_off():
    state, count, result = _dialog("""
      let count = 0;
      const result = openDialog({ title: 't', action: 'Save', body: dom.html``,
        send: () => { count += 1; lost(); } });
      await press(); await press();
      const after = state();
      element.close();
      return [after, count, await result]""")
    assert state['open'] and not state['canSend'] and state['canCancel']
    assert 'not confirmed' in state['error']
    assert count == 1
    assert result == {'values': {'name': 'a'}, 'answer': None, 'lost': True}


def test_the_caller_decides_about_a_lost_answer():
    made, not_made, unclear, broken = (_dialog(f"""
      const result = openDialog({{ title: 't', action: 'Save', body: dom.html``, send: lost,
                                   check: {check} }});
      await press();
      const after = state();
      element.close();
      return [after.open, after.open && after.canSend, (await result)?.lost ?? null]""")
        for check in ('() => true', '() => false', '() => null', "() => { throw new Error('x'); }"))
    assert made == [False, False, False]
    assert not_made == [True, True, None]
    assert unclear == broken == [True, False, True]


# Catches a reset link that stays in the page after the dialog is closed.
def test_a_result_stays_open_and_is_gone_after_closing():
    shown, after, result = _dialog("""
      const result = openDialog({ title: 't', action: 'Create', body: dom.html``,
        send: (values, dialog) => { dialog.show(dom.html`<code>secret</code>`); } });
      await press();
      const shown = [state().open, state().canSend, parts.body.innerHTML];
      element.close();
      return [shown, [parts.body.innerHTML, element.isRemoved], await result]""")
    assert shown == [True, False, '<code>secret</code>']
    assert after == ['', True]
    assert 'secret' not in json.dumps(result)


def test_own_buttons_share_the_guard():
    assert _dialog("""
      let dialog, count = 0;
      openDialog({ title: 't', body: dom.html``, setup: (made) => { dialog = made; } });
      const work = async () => { count += 1; await settle(); };
      const done = await Promise.all([dialog.run(work), dialog.run(work)]);
      return [done, count]""") == [[True, False], 1]


def test_a_question_answers_yes_or_no():
    assert _dialog("""
      const ask = () => confirmDialog({ title: 't', text: 'x', action: 'Destroy' });
      const yes = ask(); await press();
      const no = ask(); element.close();
      return [await yes, await no]""") == [True, False]
