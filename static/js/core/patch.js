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
 * Put data-key on everything that is repeated, or that can come and go. A key
 * is unique among its neighbours. All other elements are matched by their
 * position. */

import { render } from './dom.js';

/* Written by the browser, or by copyText() in ui.js, and never by a view. New
 * markup without them must not close a dialog or forget the word of a button. */
const KEPT_ATTRIBUTES = ['open', 'data-word'];

/* Text that somebody else writes: tick() in ui.js the running times, and
 * copyText() the word "copied". */
function hasOwnText(element) {
  return element.matches('[data-seconds-left], [data-seconds-since], [data-word]');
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
  patchAttributes(old, next);
  if (!hasOwnText(old)) patchChildren(old, next);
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
      /* What is in the way goes, because an element that moves loses the
       * focus. Only when two keys change their order does one have to move. */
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

/** Makes the content of `element` equal to `markup`, which has to come from
 * html`...`, and changes only what is different. Values that a person has
 * typed or chosen stay, and so do the focus, an open dialog, a running time and
 * a button that says "copied". */
export function patch(element, markup) {
  const wanted = element.cloneNode(false);
  render(wanted, markup);
  patchChildren(element, wanted);
}
