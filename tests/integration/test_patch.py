"""patch() in static/js/core/patch.js, in a browser, because it needs a real
document: what changes on the page, and what stays as the person has left it."""

import pytest
from playwright.sync_api import Page


@pytest.fixture
def run(page: Page, base_url: str):
    """Run the body of an async function in a page with an empty <div>, `place`."""
    page.goto(f'{base_url}/auth/health')

    def run_in_page(body):
        return page.evaluate("""async (body) => {
          const load = (name) => import(`/static/js/core/${name}.js`);
          const { html } = await load('dom');
          const { patch } = await load('patch');
          const { tick } = await load('ui');
          document.body.innerHTML = '<div></div>';
          const place = document.querySelector('div');
          const AsyncFunction = (async () => {}).constructor;
          return new AsyncFunction('html', 'patch', 'tick', 'place', body)(html, patch, tick, place);
        }""", body)
    return run_in_page


def test_the_page_ends_up_as_the_markup_says(run):
    assert run("""
      const wanted = [
        html`<p class="a" title="x">one</p><ul><li data-key="1">1</li> <li data-key="2">2</li></ul>`,
        html`<p class="b">two<b>!</b></p><ul><li data-key="3">3</li> <li data-key="1">one</li></ul> end`,
        html`<ul><li data-key="1">1</li></ul><p>three</p>`,
        html`<ul><li data-key="2">2</li> <li data-key="1">1</li> <li data-key="3">3</li></ul>`,
        html`<p data-key="1">one</p><p data-key="1">the same key</p>`,
        html`<p data-key="1">one</p><p data-key="1">the same key again</p>`,
        html``,
      ];
      return wanted.filter((markup) => {
        patch(place, markup);
        return place.innerHTML !== String(markup);
      }).map(String)""") == []


# Catches a log that is built again, which a screen reader reads from the start.
def test_only_what_is_different_is_touched(run):
    assert run("""
      const log = (...lines) => html`<ol>
        ${lines.map(([key, word]) => html`<li data-key="${key}">${word}</li>
        `)}</ol>`;
      patch(place, log(['a', 'now'], ['b', 'next'], ['c', 'next']));
      const before = [...place.querySelectorAll('li')];
      const changes = [];
      new MutationObserver((records) => changes.push(...records))
        .observe(place, { subtree: true, childList: true, characterData: true, attributes: true });
      patch(place, log(['a', 'done'], ['b', 'next'], ['c', 'next'], ['d', 'now']));
      await null;
      const after = [...place.querySelectorAll('li')];
      return [before.every((line, index) => line === after[index]),
        changes.filter((change) => change.type === 'characterData').length,
        changes.flatMap((change) => [...change.addedNodes]).filter((node) => node.localName === 'li').length,
        changes.flatMap((change) => [...change.removedNodes]).filter((node) => node.localName === 'li').length]
      """) == [True, 1, 1, 0]


# Catches a page that takes the cursor away from whoever works with the keyboard.
def test_the_focus_and_what_was_typed_stay(run):
    assert run("""
      const view = (keys) => html`${keys.map((key) => html`
        <section data-key="${key}"><p>${keys.length}</p><input value="" name="${key}">
          <input type="radio" name="r${key}"></section>`)}`;
      patch(place, view(['a', 'b', 'c']));
      const field = place.querySelector('[name="b"]');
      field.focus();
      field.value = 'half typ';
      place.querySelector('[name="rb"]').checked = true;
      patch(place, view(['b', 'c', 'd']));
      patch(place, view(['x', 'b']));
      patch(place, view(['x', 'x', 'b']));
      patch(place, view(['x', 'b']));
      return [document.activeElement === field, field.value, field.isConnected,
        place.querySelector('[name="rb"]').checked]""") == [True, 'half typ', True, True]


# Catches a keyboard that is thrown back to the top of the page.
def test_the_focus_survives_a_move_and_has_a_place_when_its_element_is_gone(run):
    assert run("""
      document.body.insertAdjacentHTML('afterbegin', '<h1>title</h1>');
      const part = (key, isOff) => html`<section data-key="${key}"><h2 tabindex="-1">${key}</h2>
        ${isOff !== 'gone' && html`<button data-key="go" ${isOff && 'disabled'}>go</button>`}</section>`;
      const where = () => document.activeElement.textContent;
      const places = [];
      patch(place, html`${part('a')}${part('b')}${part('c')}`);
      const button = place.querySelector('[data-key="c"] button');
      button.focus();
      patch(place, html`${part('c')}${part('a')}${part('b')}`);
      places.push(document.activeElement === button);
      patch(place, html`${part('c', true)}${part('a')}`);
      places.push(where());
      place.querySelector('[data-key="a"] button').focus();
      patch(place, html`${part('c')}${part('a', 'gone')}`);
      places.push(where());
      patch(place, html`${part('c')}`);
      places.push(where());
      patch(place, html`<p>nothing</p>`);
      places.push(where());
      document.activeElement.blur();
      patch(place, html`${part('c')}`);
      places.push(document.activeElement === document.body);
      return places""") == [True, 'c', 'a', 'c', 'title', True]


def test_an_open_dialog_a_running_time_and_a_copied_button_stay(run):
    assert run("""
      const view = (left) => html`<dialog><p>${left}</p></dialog>
        <span data-seconds-left="${left}">text of the view</span><button data-copy="${left}">copy</button>`;
      patch(place, view(100));
      tick();
      place.querySelector('dialog').showModal();
      const button = place.querySelector('button');
      button.dataset.word = 'copy';
      button.textContent = 'copied';
      patch(place, view(50));
      const time = place.querySelector('span').textContent;
      tick();
      return [place.querySelector('dialog').open, time, place.querySelector('span').textContent,
        button.textContent, button.dataset.word, button.dataset.copy]
      """) == [True, '00:01:40', '00:00:50', 'copied', 'copy', '50']


# Catches "destroying 03:57:41 so far": the time that the lab had left.
def test_a_time_that_now_runs_the_other_way_is_a_new_one(run):
    assert run("""
      patch(place, html`<p>up <span data-seconds-left="9000">02:30:00</span></p>`);
      tick();
      patch(place, html`<p>destroying <span data-seconds-since="5">00:00:05</span></p>`);
      const texts = [place.textContent];
      tick();
      return [...texts, place.textContent]""") == ['destroying 00:00:05'] * 2


def test_a_string_is_refused_and_changes_nothing(run):
    assert run("""
      patch(place, html`<p>${'<b>text</b>'}</p>`);
      let isRefused = false;
      try { patch(place, '<i>plain string</i>'); } catch { isRefused = true; }
      return [isRefused, place.innerHTML]""") == [True, '<p>&lt;b&gt;text&lt;/b&gt;</p>']
