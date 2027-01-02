/* Patch: update a part of the page without replacing it.
 *
 * Use render() from dom.js for what is built once, or after a person has asked
 * for something else. Use patch() for what the page shows again every few
 * seconds while somebody reads it: the steps of a launch, running labs, a
 * scoreboard. render() throws the old elements away, and with them the focus, a
 * half-typed value and the place of a screen reader, which then reads a whole
 * log again. patch() keeps every element that is still there.
 *
 *     patch(place, html`${labs.map((lab) => html`
 *       <section data-key="${lab.launch}">...</section>`)}`);
 *
 * Put data-key on everything that is repeated, or that can come and go: rows,
 * buttons, the parts of a panel. It says what the element means, for example
 * the action of a button, and is unique among its neighbours. All other
 * elements are matched by their position.
 *
 * The focus stays on the same element. If that is gone or switched off, the
 * focus goes to the heading of the closest part that is still there, which
 * needs tabindex="-1", and in the end to the title of the page. */

import { render } from './dom.js';

/* Written by the browser, by copyText() in ui.js or by pages/terminals.js, and
 * never by a view. New markup without them must not close a dialog, forget the
 * word of a button, or that somebody has scrolled away from the end of a text. */
const KEPT_ATTRIBUTES = ['open', 'data-word', 'data-away'];

/* Text that somebody else writes: tick() in ui.js the running times, and
 * copyText() the word "copied". A time that ran down and now runs up is another
 * one, so its text is new. */
function keepsItsText(old, next) {
  return old.hasAttribute('data-word') || ['data-seconds-left', 'data-seconds-since']
    .some((name) => old.hasAttribute(name) && next.hasAttribute(name));
}

function keyOf(node) {
  return node.nodeType === Node.ELEMENT_NODE ? node.getAttribute('data-key') : null;
}

function patchAttributes(old, next) {
  for (const { name } of [...old.attributes]) {
    if (!next.hasAttribute(name) && !KEPT_ATTRIBUTES.includes(name)) old.removeAttribute(name);
  }
  for (const { name, value } of next.attributes) {
    if (old.getAttribute(name) !== value) old.setAttribute(name, value);
  }
}

function patchNode(old, next) {
  if (old.nodeType !== Node.ELEMENT_NODE) {
    if (old.data !== next.data) old.data = next.data;
    return;
  }
  const isKept = keepsItsText(old, next);
  patchAttributes(old, next);
  if (!isKept) patchChildren(old, next);
}

function removeAndNext(node) {
  const after = node.nextSibling;
  node.remove();
  return after;
}

function patchChildren(parent, wanted) {
  /* Keep as many elements of each key as are wanted. That is one, but should two
   * have the same key after all, nothing gets lost. */
  const wantedKeys = [...wanted.children].map(keyOf);
  const keyed = new Map(wantedKeys.map((key) => [key, []]));
  for (const child of [...parent.children]) {
    const key = keyOf(child);
    if (key === null) continue;
    const index = wantedKeys.indexOf(key);
    if (index === -1) {
      child.remove();
    } else {
      wantedKeys.splice(index, 1);
      keyed.get(key).push(child);
    }
  }

  let place = parent.firstChild;
  for (const next of [...wanted.childNodes]) {
    const key = keyOf(next);
    const isSamePlace = place && keyOf(place) === null && place.nodeName === next.nodeName;
    const old = key === null ? isSamePlace && place : keyed.get(key).shift();
    if (old && old.nodeName === next.nodeName) {
      /* What is in the way goes, because moving costs an element its focus for a
       * moment. Only when two keys change their order does one have to move. */
      while (place !== old && place && keyOf(place) === null) place = removeAndNext(place);
      if (old === place) place = place.nextSibling;
      else parent.insertBefore(old, place);
      patchNode(old, next);
    } else {
      parent.insertBefore(next, place);
    }
  }
  while (place) place = removeAndNext(place);
}

/** Puts the focus on the title of the page: the place to go on from when
 * nothing closer is left. */
export function focusTitle() {
  const title = document.querySelector('h1');
  if (!title) return;
  title.tabIndex = -1;
  title.focus({ preventScroll: true });
}

/* `focused` had the focus before, and `parts` are the elements around it, from
 * the inside to the outside. */
function restoreFocus(focused, parts) {
  const isUsable = focused.isConnected && !focused.disabled;
  if (isUsable && document.activeElement === focused) return;
  const heading = () => parts.filter((part) => part.isConnected)
    .map((part) => part.querySelector('[tabindex="-1"]')).find(Boolean);
  const target = isUsable ? focused : heading();
  if (target) target.focus({ preventScroll: true });
  else focusTitle();
}

/** Makes the content of `element` equal to `markup`, which has to come from
 * html`...`, and changes only what is different. Values that a person has
 * typed or chosen stay, and so do the focus, an open dialog, a running time and
 * a button that says "copied". */
export function patch(element, markup) {
  const wanted = element.cloneNode(false);
  render(wanted, markup);

  const focused = element.contains(document.activeElement) ? document.activeElement : null;
  const parts = [];
  for (let part = focused; part && part !== element; part = part.parentElement) parts.push(part.parentElement);
  patchChildren(element, wanted);
  if (focused && focused !== element) restoreFocus(focused, parts);
}
