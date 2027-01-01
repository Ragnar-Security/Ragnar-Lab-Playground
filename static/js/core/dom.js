/* Markup: the one place where data becomes HTML.
 *
 * Names of labs, hosts, teams and people come from students, imports and the
 * lab catalog. Markup in such a name must never run, least of all in the
 * session of an administrator. So every page builds its HTML with `html`, and
 * puts it on the page with `render`, which accepts nothing else. */

const ENTITIES = { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' };

/* A piece of finished HTML. Not exported: only `html` and `raw` make one, so
 * an object that came from the server can never pass for one. */
class Markup {
  #text;

  constructor(text) {
    this.#text = text;
  }

  toString() {
    return this.#text;
  }
}

function toMarkup(value) {
  if (value instanceof Markup) return String(value);
  if (Array.isArray(value)) return value.map(toMarkup).join('');
  if (value === null || value === undefined || value === false) return '';
  return String(value).replace(/[&<>"']/g, (character) => ENTITIES[character]);
}

/** Builds HTML from a template. Use it for every piece of markup:
 *
 *     html`<td title="${host.name}">${host.name}</td>`
 *
 * - Every value is escaped. A value that is itself html`...` stays as it is.
 * - A list is joined: html`<ul>${hosts.map((host) => html`<li>${host}</li>`)}</ul>`
 * - null, undefined and false print nothing: html`${isMine && html`<b>you</b>`}`.
 *   For an attribute that needs the word, write ${String(isOpen)}.
 *
 * Always put quotes around an attribute. Never put a value into a script, a
 * style or an event attribute, and check an address before it goes into href:
 * escaping does not make "javascript:..." harmless. */
export function html(strings, ...values) {
  return new Markup(strings.reduce(
    (text, part, index) => text + toMarkup(values[index - 1]) + part));
}

/** Declares a string to be safe HTML. Only for tests: in a page it would
 * switch off the protection that `html` gives. */
export function raw(text) {
  return new Markup(String(text));
}

/** Replaces the content of an element. The only place that sets innerHTML;
 * it refuses a plain string, because nobody has escaped that. To show plain
 * text, set element.textContent instead. */
export function render(element, markup) {
  if (!(markup instanceof Markup)) {
    throw new TypeError('render() needs markup made with html`...`');
  }
  element.innerHTML = String(markup);
}
