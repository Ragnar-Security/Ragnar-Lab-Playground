"""The shared scripts of the pages, run in Node: escaping, tables, times, keys
and how a request can end."""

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
      return String(dom.html`<ul>${items}</ul>${input.names}${dom.raw('<hr>')}`)""",
                  names=['a & b', HOSTILE])
    assert markup == (f'<ul><li>a &amp; b</li><li>{ESCAPED}</li></ul>a &amp; b{ESCAPED}<hr>')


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
    assert markup.count(ESCAPED) == 3
    for head in ('host', 'place', 'actions'):
        assert f'data-label="{head}"' in markup
    assert 'class="soft only-wide" data-label="place"' in markup


def test_a_table_without_rows_says_so():
    assert _run("return String(ui.table({ label: 'labs', columns: [], rows: [], empty: 'No labs.' }))"
                ) == '<p class="panel__body prose">No labs.</p>'


def test_durations():
    assert _run("""return [14261, 59.9, 0, -5, 186_461].map((s) => ui.duration(s))
      .concat(ui.duration(2530, { short: true }), ui.duration(186_461, { short: true }))""") == [
        '03:57:41', '00:00:59', '00:00:00', '00:00:00', '2d 03:47:41', '00:42', '2d 03:47']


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
    """How a request ends when fetch answers with `answer`, a script."""
    return _run(f"""
      const went = [], sent = [];
      globalThis.window = {{ location: {{ pathname: '/labs', assign: (to) => went.push(to) }} }};
      globalThis.fetch = async (path, options) => {{ sent.push([path, options]); {answer} }};
      let outcome;
      try {{ outcome = {{ body: await {call} }}; }} catch (error) {{
        const {{ name, message, status, body, lost }} = error;
        outcome = {{ name, message, status, body, lost }};
      }}
      const [[path, {{ method, body, headers }}]] = sent;
      return {{ ...outcome, went, sent: [method, path, typeof body === 'string' ? body : null,
                                         headers['Content-Type'] ?? null] }}""")


def test_an_answer_is_returned():
    result = _request("return new Response('{\"success\": true, \"n\": 1}')")
    assert result['body'] == {'success': True, 'n': 1}
    assert result['sent'] == ['POST', '/create', '{"lab":"a"}', 'application/json']
    assert _request('return new Response(null, { status: 204 })', "api.get('/x')")['body'] is None


# The portal refuses some requests with status 200.
@pytest.mark.parametrize('status', [200, 409, 503])
def test_a_refusal_carries_the_words_of_the_portal(status):
    result = _request("return new Response(JSON.stringify({ success: false, error: 'No room.', n: 2 }),"
                      f" {{ status: {status} }})")
    assert result['name'] == 'ApiError'
    assert (result['message'], result['status'], result['lost']) == ('No room.', status, False)
    assert result['body']['n'] == 2


# Catches "failed" on the page although the portal may have done the work.
@pytest.mark.parametrize('answer', [
    "throw new TypeError('Failed to fetch')",
    "return { status: 200, ok: true, text: async () => { throw new TypeError('network error'); } }",
    "return new Response('', { status: 502 })",
    "return new Response('<h1>Gateway Timeout</h1>', { status: 504 })",
    "return new Response('<h1>Sign in to the guest network</h1>', { status: 200 })",
])
def test_no_answer_of_the_portal_is_lost_not_failed(answer):
    result = _request(answer)
    assert (result['name'], result['lost'], result['body']) == ('ApiError', True, None)


def test_an_error_page_of_the_portal_is_not_shown_as_text():
    result = _request("return new Response('<h1>Internal Server Error</h1>', { status: 500 })")
    assert (result['lost'], result['message']) == (False, 'The portal answered with an error (500).')


def test_an_ended_session_leads_to_the_form_and_back():
    result = _request("return new Response('{\"success\": false, \"error\": \"x\"}', { status: 401 })")
    assert result['went'] == ['/?next=%2Flabs']
