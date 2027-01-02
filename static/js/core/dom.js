/* Markup: the one place where data becomes HTML.
 *
 * Names of labs, hosts, teams and people come from students, imports and the
 * lab catalog. Markup in such a name must never run, least of all in the
 * session of an administrator. So every page builds its HTML with `html`, and
 * puts it on the page with `render`, which accepts nothing else. */

const ENTITIES = { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' };

/* A piece of finished HTML. Not exported: only `html` makes one, so nothing
 * that came from the server, string or object, can ever pass for one. */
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
 * style, an event attribute or the name of an attribute. An address for href
 * goes through sitePath() or externalUrl() first: escaping does not make
 * "javascript:..." harmless. */
export function html(strings, ...values) {
  return new Markup(strings.reduce(
    (text, part, index) => text + toMarkup(values[index - 1]) + part));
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

/* A host that no address can name, to see whether a path stays on the site */
const THIS_SITE = 'http://this-site.invalid';

function parseUrl(value, base) {
  if (typeof value !== 'string') return null;
  try {
    return new URL(value, base);
  } catch {
    return null;
  }
}

/** Checks a link to a page of this portal, such as "/labs" or "/launch#lab=x".
 * Returns it, or null if it leads anywhere else. Leave the link out then:
 *
 *     ${path && html`<a class="link" href="${path}">open</a>`} */
export function sitePath(value) {
  const url = parseUrl(value, THIS_SITE);
  if (!url || url.origin !== THIS_SITE || !value.startsWith('/')) return null;
  return url.pathname + url.search + url.hash;
}

/** Checks a link to another website, such as the VPN instructions of an
 * operator. Returns the full address, or null if it is not http or https, or
 * if it holds a user name, which can make it look like another site. */
export function externalUrl(value) {
  const url = parseUrl(value);
  if (!url || !['http:', 'https:'].includes(url.protocol)) return null;
  return url.username || url.password ? null : url.href;
}
