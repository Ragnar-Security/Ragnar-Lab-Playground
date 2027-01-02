"""Look at pages in a real browser and report what a person would trip over.

    uv run python tests/preview/check_pages.py --pages components,launch
    uv run python tests/preview/check_pages.py --pages launch --pictures build/
    uv run python tests/preview/check_pages.py --self-test

It starts the preview (app.py) by itself, or uses a running one with --url.
Each page is opened at every width, on small ones as a touch screen and once with
text twice as large, and checked for:

    sideways   the page or a part of it scrolls sideways
    clipped    text that is cut off or runs out of its box
    touch      something to click that is too small
    zoom       a field whose text is so small that phones zoom in on it
    contrast   text or the frame of a field that is too close to its background
    focus      something that shows no ring when the Tab key reaches it, that
               a fixed bar covers, or that does not get the focus back when
               its dialog closes
    names      two buttons of a table with the same name for a screen reader,
               or a table that hides its headings from it
    console    an error or a warning in the console of the browser
    foreign    a request to another host

Buttons that open a dialog (aria-haspopup="dialog" or data-dialog) are pressed,
and the dialog is checked too, as is the menu of small screens. Prints one line
per finding and exits with 1 if there is any. It is a tool to run by hand, not
part of the test suite; --self-test proves on a broken page that each check can
find something.
"""

import argparse
import logging
import sys
import threading
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import urlencode, urlsplit

from playwright.sync_api import sync_playwright

# Width, height, touch screen, size of the text in percent. 1024 is a small
# laptop as well as a tablet. 320 is a wide screen at 400 percent zoom.
SCREENS = (
    (320, 640, True, 100), (360, 740, True, 100), (390, 844, True, 100), (390, 844, True, 200),
    (768, 1024, True, 100), (1024, 768, True, 100), (1024, 768, False, 100), (1440, 900, False, 100),
)

# The account with the longest name; app.py has the same one.
LONG_LOGIN = 'first.middle.last-name-that-goes-on@students.example.edu'

# Name for --pages: address, account, expected status.
PAGES = {
    'components': ('/components?' + urlencode({'login': LONG_LOGIN}), None, 200),
    'error': ('/machines', 'student', 403),
    **{name: (f'/{name}', LONG_LOGIN, 200) for name in (
        'launch', 'labs', 'vpn', 'machines', 'people', 'groups', 'access', 'settings')},
    # On a small screen, the details of a lab are only there with its name in the address.
    **{f'launch-{name}': (f'/launch?case=all#lab={lab}', login, 200) for name, lab, login in (
        ('details', 'Small+Domain', 'student'), ('desktop', 'Windows+Desktop', 'student'),
        ('choice', 'Team+Lab', LONG_LOGIN),
        ('long-name', 'Extraordinarily-Long-Name-Without-Any-Space-In-It-0123456789', 'student'))},
    # What the portal itself answers, with the labs in the database
    'labs-student': ('/labs', 'student', 200),
    'settings-errors': ('/settings?case=errors', LONG_LOGIN, 200),
    'machines-examples': ('/machines?case=all', LONG_LOGIN, 200),
    # Every example of a job and of a lab. A lab that a job is destroying is not shown
    # itself, so the unusual ones also have a page without jobs.
    'labs-all': ('/labs?case=all', 'student', 200),
    'labs-unusual': ('/labs?case=no_address,partly,broken,unreachable,unknown', 'student', 200),
    'labs-all-staff': ('/labs?case=all', LONG_LOGIN, 200),
    # The game in the database, and the examples of scenarios/game.py
    'koth': ('/koth', LONG_LOGIN, 200),
    'koth-manage': ('/admin/koth', LONG_LOGIN, 200),
    'pretend-hosts': ('/preview/game', 'student', 200),
    **{f'koth-{name}': (f'/koth?game={name}', LONG_LOGIN, 200) for name in (
        'none', 'one-network', 'two-networks', 'four-networks', 'six-networks', 'two-teams',
        'three-teams', 'twelve-teams', 'hidden', 'hidden-own-host', 'watching', 'redeploying',
        'no-limit', 'ends-soon', 'unknown-networks')},
    **{f'koth-manage-{name}': (f'/admin/koth?game={name}', LONG_LOGIN, 200) for name in (
        'none', 'draft', 'deploying', 'cut-off', 'running', 'no-flags', 'two-teams', 'twelve-teams')},
    # For people who are not signed in.
    'signin': ('/', None, 200),
    **{name: (f'/{name}', None, 200) for name in ('register', 'reset-password')},
}

# Runs in the page. `scope` is the open dialog or the whole page; returns
# [check, element, detail] lists.
FIND_PROBLEMS = r"""
({ touch }) => {
  const scope = document.querySelector('dialog[open]') ?? document.body;
  const found = [];
  const report = (check, element, detail) => found.push([check, describe(element), detail]);

  function describe(element) {
    const text = String(element.getAttribute('aria-label') || element.innerText || element.value || '')
      .trim().replace(/\s+/g, ' ').slice(0, 40);
    const name = element.id ? `#${element.id}` : [...element.classList].map((c) => `.${c}`).join('');
    return `<${element.localName}${name}> "${text}"`;
  }
  /* Text that is only for screen readers is clipped to nothing. */
  function isClippedAway(element) {
    for (let node = element; node; node = node.parentElement) {
      if (getComputedStyle(node).clipPath === 'inset(50%)') return true;
    }
    return false;
  }
  const visible = (element) => element.checkVisibility({ visibilityProperty: true })
    && element.getClientRects().length > 0 && !isClippedAway(element);

  /* ---- Colors. A canvas turns every notation into numbers. ---- */
  const canvas = new OffscreenCanvas(1, 1).getContext('2d', { willReadFrequently: true });
  function rgba(color) {
    canvas.clearRect(0, 0, 1, 1);
    canvas.fillStyle = color;
    canvas.fillRect(0, 0, 1, 1);
    const [r, g, b, a] = canvas.getImageData(0, 0, 1, 1).data;
    return [r, g, b, a / 255];
  }
  const over = (top, back) => [0, 1, 2].map((i) => top[i] * top[3] + back[i] * (1 - top[3]));
  function backgroundOf(element) {
    const layers = [];
    for (let node = element; node; node = node.parentElement) {
      const color = rgba(getComputedStyle(node).backgroundColor);
      if (color[3] > 0) layers.push(color);
      if (color[3] === 1) break;
    }
    return layers.reverse().reduce((back, layer) => over(layer, back), [255, 255, 255]);
  }
  function opacityOf(element) {
    let opacity = 1;
    for (let node = element; node; node = node.parentElement) opacity *= getComputedStyle(node).opacity;
    return opacity;
  }
  function luminance(color) {
    const [r, g, b] = color.map((c) => (c /= 255) <= 0.04045 ? c / 12.92 : ((c + 0.055) / 1.055) ** 2.4);
    return 0.2126 * r + 0.7152 * g + 0.0722 * b;
  }
  function contrast(color, back, opacity = 1) {
    const front = rgba(color);
    front[3] *= opacity;
    const [a, b] = [luminance(over(front, back)), luminance(back)];
    return (Math.max(a, b) + 0.05) / (Math.min(a, b) + 0.05);
  }
  window.checkPagesHelpers = { backgroundOf, contrast, describe };

  /* ---- Sideways ---- */
  const width = document.documentElement.clientWidth;
  if (document.documentElement.scrollWidth > width) {
    report('sideways', document.body, `page is ${document.documentElement.scrollWidth}px wide on ${width}px`);
  }
  const all = [...scope.querySelectorAll('*')].filter(visible);
  for (const element of all) {
    const style = getComputedStyle(element);
    if (['auto', 'scroll'].includes(style.overflowX) && element.scrollWidth > element.clientWidth + 1
        && !element.matches('input, textarea, select')) {
      report('sideways', element, 'scrolls inside itself');
    }
    const box = element.getBoundingClientRect();
    if (box.width > 1 && (box.right > width + 1 || box.left < -1) && !element.closest('.skip')) {
      report('sideways', element, `reaches from ${Math.round(box.left)} to ${Math.round(box.right)}px`);
    }
  }

  /* ---- Text: clipped, and its contrast ---- */
  const texts = document.createTreeWalker(scope, NodeFilter.SHOW_TEXT);
  while (texts.nextNode()) {
    const node = texts.currentNode;
    const element = node.parentElement;
    if (!node.data.trim() || !visible(element) || element.closest('option, textarea, meter, .skip')) continue;
    const style = getComputedStyle(element);
    const range = document.createRange();
    range.selectNodeContents(node);
    const text = range.getBoundingClientRect();

    /* A box that cuts on purpose has the whole text in its title. */
    let isOwnBox = true;
    for (let box = element; box && box !== document.documentElement; box = box.parentElement) {
      const { display, overflowX, overflowY } = getComputedStyle(box);
      if (display === 'inline' || display === 'contents') continue;
      const edge = box.getBoundingClientRect();
      const cutX = (isOwnBox || overflowX !== 'visible') && (text.right > edge.right + 1 || text.left < edge.left - 1);
      const cutY = ['hidden', 'clip'].includes(overflowY) && (text.bottom > edge.bottom + 3 || text.top < edge.top - 3);
      if ((cutX || cutY) && !box.closest('[title]')) {
        report('clipped', element, overflowX === 'visible' ? 'runs out of its box' : 'is cut off');
        break;
      }
      isOwnBox = false;
    }

    if (!element.closest(':disabled')) {
      const size = parseFloat(style.fontSize);
      const needed = size >= 24 || (size >= 18.66 && Number(style.fontWeight) >= 700) ? 3 : 4.5;
      const ratio = contrast(style.color, backgroundOf(element), opacityOf(element));
      if (ratio < needed) report('contrast', element, `text has ${ratio.toFixed(2)}, needs ${needed}`);
    }
  }

  /* ---- Fields ---- */
  for (const field of scope.querySelectorAll('input, select, textarea')) {
    const style = getComputedStyle(field);
    if (!visible(field) || field.disabled || Number(style.opacity) === 0) continue;
    const isText = !['checkbox', 'radio'].includes(field.type);
    if (isText) {
      const back = backgroundOf(field);
      const ratio = Math.min(contrast(style.color, back),
        field.placeholder ? contrast(getComputedStyle(field, '::placeholder').color, back) : 21);
      if (ratio < 4.5) report('contrast', field, `text has ${ratio.toFixed(2)}, needs 4.5`);
      if (touch && parseFloat(style.fontSize) < 16) report('zoom', field, `text of ${style.fontSize}`);
    }
    /* The frame belongs to the field itself or to a box around it. */
    let frame = field;
    while (frame && parseFloat(getComputedStyle(frame).borderTopWidth) === 0) frame = frame.parentElement;
    const ratio = frame ? contrast(getComputedStyle(frame).borderTopColor, backgroundOf(frame.parentElement)) : 1;
    if (ratio < 3) report('contrast', field, `frame has ${ratio.toFixed(2)}, needs 3`);
  }

  /* ---- Touch: what a finger has to hit. Links inside a sentence are exempt. ---- */
  const least = touch ? 44 : 24;
  for (const control of scope.querySelectorAll('a[href], button, input, select, textarea, summary')) {
    if (!visible(control) || control.disabled || control.closest('.skip')) continue;
    if (control.matches('a') && getComputedStyle(control).display === 'inline' && control.closest('p')) continue;
    const box = (control.closest('label') ?? control).getBoundingClientRect();
    if (box.width < least - 0.5 || box.height < least - 0.5) {
      report('touch', control, `${Math.round(box.width)} x ${Math.round(box.height)}px, needs ${least}`);
    }
  }

  /* ---- Names: what a screen reader says in a table ---- */
  for (const table of scope.querySelectorAll('table')) {
    const names = new Set();
    for (const button of table.querySelectorAll('button')) {
      const name = button.getAttribute('aria-label') || button.innerText.trim();
      if (visible(button) && names.has(name)) report('names', button, 'another button here has this name');
      names.add(name);
    }
    for (const head of table.querySelectorAll('thead, th:not(.only-wide)')) {
      if (visible(table) && getComputedStyle(head).display === 'none') {
        report('names', head, 'is hidden from screen readers');
      }
    }
  }
  return found;
}
"""

# Runs after each Tab. Returns null when the focus has left the page or is back
# at an element it has visited; otherwise a list of problems.
FOCUS_PROBLEMS = r"""
() => {
  const { backgroundOf, contrast, describe } = window.checkPagesHelpers;
  const element = document.activeElement;
  if (!element || element === document.body || element.dataset.checked) return null;
  element.dataset.checked = 'yes';
  const problems = [];

  /* The ring may be drawn by the box around a field. */
  const ring = [element, element.parentElement].find((node) => {
    const { outlineStyle, outlineWidth, outlineColor } = getComputedStyle(node);
    return outlineStyle !== 'none' && parseFloat(outlineWidth) >= 2
      && contrast(outlineColor, backgroundOf(node.parentElement)) >= 3;
  });
  if (!ring) problems.push(['focus', describe(element), 'shows no ring']);

  const box = (element.closest('label') ?? element).getBoundingClientRect();
  const [from, to] = [Math.max(box.top, 0), Math.min(box.bottom, innerHeight)];
  const isShown = from < to && [0.1, 0.3, 0.5, 0.7, 0.9].some((part) => {
    const top = document.elementFromPoint(box.left + box.width / 2, from + (to - from) * part);
    return top && (element.contains(top) || top.closest('label')?.contains(element));
  });
  if (!isShown) problems.push(['focus', describe(element), 'is covered or outside of the window']);
  return problems;
}
"""

DIALOG_OPENERS = '[aria-haspopup="dialog"], [data-dialog]'

# One defect for each check.
BROKEN_PAGE = """<!DOCTYPE html><html lang="en"><title>broken</title>
<body style="margin:0;background:#000;color:#fff;font:16px sans-serif">
<p style="width:3000px">wide</p>
<p style="width:60px;white-space:nowrap;overflow:hidden">this text does not fit</p>
<p style="color:#444">grey on black</p>
<button style="height:10px;padding:0">low</button>
<label>field <input style="font-size:12px;min-height:60px;border:1px solid #222;background:#000;color:#fff"></label>
<button style="outline:none;width:80px;height:60px">no ring</button>
<table><tr><td><button style="width:80px;height:60px">copy</button></td>
<td><button style="width:80px;height:60px">copy</button></td></tr></table>
<img src="http://elsewhere.invalid/picture.png" alt="">
<script>console.error('broken on purpose')</script>"""


def _tab_through(page):
    """Press Tab until the focus comes back, and check each stop."""
    problems = []
    page.evaluate('document.activeElement?.blur()')
    while True:
        page.keyboard.press('Tab')
        found = page.evaluate(FOCUS_PROBLEMS)
        if found is None:
            break
        problems += found
    page.evaluate("document.querySelectorAll('[data-checked]').forEach("
                  "(element) => delete element.dataset.checked)")
    return problems


def _look(page, touch):
    return page.evaluate(FIND_PROBLEMS, {'touch': touch}) + _tab_through(page)


def _check_states(page, touch, picture):
    """Check the page as it opens, then its menu, then each of its dialogs, also
    those that only open from the menu."""
    states = [('', _look(page, touch))]
    picture('')
    menu = page.locator('.topbar__menu')
    has_menu = menu.is_visible()
    if has_menu:
        menu.click()
        states.append(('menu', _look(page, touch)))
        # Tab has left the menu and closed it.
        if menu.get_attribute('aria-expanded') == 'false':
            menu.click()
        picture('menu')
        menu.click()
    for number in range(page.locator(DIALOG_OPENERS).count()):
        opener = page.locator(DIALOG_OPENERS).nth(number)
        in_menu = has_menu and opener.evaluate("element => element.closest('#menu') !== null")
        if in_menu:
            menu.click()
        if not opener.is_visible():
            continue
        name = f'dialog-{number + 1}'
        opener.click()
        page.locator('dialog[open]').wait_for()
        problems = _look(page, touch)
        picture(name)
        page.keyboard.press('Escape')
        page.locator('dialog[open]').wait_for(state='detached')
        # The menu closes when one of its dialogs opens, so its button is next.
        back = menu if in_menu else opener
        if not back.evaluate('element => element === document.activeElement'):
            problems.append(('focus', name, 'does not give the focus back'))
        states.append((name, problems))
    return states


def check_page(browser, base_url, name, pictures=None):
    """Every finding for one page as (screen, state, check, element, detail)."""
    path, login, expected_status = PAGES[name]
    host = urlsplit(base_url).netloc
    findings = []
    for width, height, touch, text_size in SCREENS:
        screen = f'{width}{" touch" if touch else ""}{" large" if text_size > 100 else ""}'
        context = browser.new_context(
            viewport={'width': width, 'height': height}, has_touch=touch, is_mobile=touch,
            reduced_motion='reduce')
        if login:
            answer = context.request.post(f'{base_url}/auth/login',
                                          form={'login_id': login, 'password': login})
            if not answer.ok or not answer.json()['success']:
                sys.exit(f'cannot sign in as {login}: {answer.text()[:200]}')
        page = context.new_page()
        events = _listen(page, host, ignore_url=None if expected_status == 200 else base_url + path)
        response = page.goto(base_url + path, wait_until='networkidle')
        if response.status != expected_status:
            sys.exit(f'{path} answered {response.status}, not {expected_status}')
        page.evaluate('size => { document.documentElement.style.fontSize = `${size}%`; }', text_size)
        page.evaluate('document.fonts.ready')

        def picture(state):
            if pictures:
                label = '-'.join(filter(None, (name, screen.replace(' ', '-'), state)))
                page.screenshot(path=pictures / f'{label}.png', full_page=not state)

        for state, problems in _check_states(page, touch, picture):
            findings += [(screen, state, *problem) for problem in problems]
        findings += [(screen, '', *event) for event in events]
        context.close()
    return findings


def _listen(page, host, ignore_url=None):
    """Collect console messages and foreign requests of `page` from now on."""
    events = []

    def on_console(message):
        if message.type in ('error', 'warning') and message.location.get('url') != ignore_url:
            events.append(('console', message.location.get('url', ''), message.text))

    def on_request(request):
        target = urlsplit(request.url)
        if target.scheme in ('http', 'https') and target.netloc != host:
            events.append(('foreign', request.url, request.resource_type))

    page.on('console', on_console)
    page.on('pageerror', lambda error: events.append(('console', page.url, str(error))))
    page.on('request', on_request)
    return events


def self_test(browser):
    """Names of the checks that find nothing on a page full of defects."""
    context = browser.new_context(viewport={'width': 390, 'height': 844}, has_touch=True, is_mobile=True)
    page = context.new_page()
    events = _listen(page, 'localhost')
    page.set_content(BROKEN_PAGE)
    found = {problem[0] for problem in _look(page, True) + events}
    return {'sideways', 'clipped', 'touch', 'zoom', 'contrast', 'focus', 'names', 'console', 'foreign'} - found


@contextmanager
def _running_preview():
    """Serve the preview from this process on a free port."""
    sys.path[0] = str(Path(__file__).resolve().parents[2])
    logging.getLogger('werkzeug').setLevel(logging.ERROR)  # no line per request
    from werkzeug.serving import make_server
    from tests.preview.app import HOST, create_preview_app

    server = make_server(HOST, 0, create_preview_app(bad_names=True), threaded=True)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        yield f'http://{HOST}:{server.server_port}'
    finally:
        server.shutdown()


def main():
    parser = argparse.ArgumentParser(description=__doc__.split('\n')[0])
    parser.add_argument('--pages', default=','.join(PAGES),
                        help='page names with commas between them (default: %(default)s)')
    parser.add_argument('--url', help='address of a preview that is already running')
    parser.add_argument('--pictures', type=Path, help='folder for a picture of every page and state')
    parser.add_argument('--self-test', action='store_true', help='check the checks')
    options = parser.parse_args()
    names = options.pages.split(',')
    if not set(names) <= set(PAGES):
        parser.error(f'unknown page in {options.pages!r}')

    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        if options.self_test:
            blind = self_test(browser)
            print(f'found nothing: {", ".join(sorted(blind))}' if blind else 'every check works')
            return 1 if blind else 0

        if options.pictures:
            options.pictures.mkdir(parents=True, exist_ok=True)
        total = 0
        with _running_preview() if not options.url else _given(options.url) as base_url:
            for name in names:
                findings = check_page(browser, base_url, name, options.pictures)
                total += len(findings)
                print(f'{name}: {len(findings) or "no"} findings')
                for screen, state, check, element, detail in findings:
                    print(f'  {screen:>15} {state:<9} {check:<8} {element}: {detail}')
        return 1 if total else 0


@contextmanager
def _given(url):
    yield url.rstrip('/')


if __name__ == '__main__':
    sys.exit(main())
