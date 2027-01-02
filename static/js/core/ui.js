/* Parts of the interface that more than one page needs.
 *
 * table, rowButton, copyButton, plural, duration, countdown and elapsed return
 * markup or text and touch nothing, so a view can use them and a test can run them in
 * Node. The others work on the page. Dialogs are in dialog.js. */

import { html, render } from './dom.js';


/* Tables ================================================================== */

function tableRow(row, columns, rowClass, rowKey) {
  return html`<tr role="row" class="${rowClass(row)}"${
    rowKey && html` data-key="${rowKey(row)}"`}>${columns.map((column) => html`
    <td role="cell" class="${columnClass(column)}" data-label="${column.head}">${column.cell(row)}</td>`)}
  </tr>`;
}

function columnClass({ class: name = '', wide = false }) {
  return [name, wide && 'only-wide'].filter(Boolean).join(' ');
}

/** Returns a table. Use it for every table: on a small screen each row becomes
 * a block, and only this function makes sure that every value then has its
 * heading.
 *
 *     table({
 *       label: 'Hosts of this lab',
 *       rows: lab.hosts,
 *       columns: [
 *         { head: 'host', cell: (host) => host.name },
 *         { head: 'size', cell: (host) => host.size, class: 'soft', wide: true },
 *         {
 *           head: 'actions',
 *           cell: (host) => rowButton('restart', host.name, { action: 'restart', id: host.id }),
 *           class: 'row-actions',
 *         },
 *       ],
 *       empty: 'This lab has no hosts.',
 *     })
 *
 * - label     what the table shows, for screen readers
 * - columns   head, and cell(row), which returns text or html`...`. Optional:
 *             class (short, num, text, soft, row-actions), and wide: true for a
 *             detail that small screens leave out. The heading of a column
 *             with row-actions is only read out.
 * - empty     the sentence to show when there are no rows
 * - rowClass  rowClass(row) returns is-mine, is-off or nothing
 * - rowKey    rowKey(row) returns what tells this row apart from all others, for
 *             example its id. Needed where patch() shows the table again.
 * - stack     false for two or three short columns that fit on a phone
 * - headless  true if the values explain themselves; the headings are then
 *             only read out */
export function table({
  label, columns, rows, empty, rowClass = () => null, rowKey = null, stack = true, headless = false,
}) {
  if (!rows.length) return html`<p class="panel__body prose">${empty}</p>`;
  /* The roles say what the elements are anyway. They are needed because
   * browsers forget it when the style sheet turns rows into blocks. */
  return html`
    <table class="table${stack && ' table--stack'}" role="table" aria-label="${label}">
      <thead role="rowgroup" class="${headless && 'visually-hidden'}">
        <tr role="row">${columns.map((column) => html`
          <th role="columnheader" scope="col" class="${columnClass(column)}">${
            column.class === 'row-actions'
              ? html`<span class="visually-hidden">${column.head}</span>`
              : column.head}</th>`)}
        </tr>
      </thead>
      <tbody role="rowgroup">${rows.map((row) => tableRow(row, columns, rowClass, rowKey))}</tbody>
    </table>`;
}

/** Returns a small button for one row of a table or a list. `name` is the name
 * of the row: who cannot see the table would otherwise hear "manage, manage,
 * manage". `data` becomes data attributes, for the one click listener of the
 * page: rowButton('manage', 'student01', { action: 'manage', id: 7 }).
 *
 * With opensDialog, for a button that opens a dialog: screen readers say so,
 * and tests/preview/check_pages.py opens the dialog to check it too. */
export function rowButton(text, name, data = {}, { opensDialog = false } = {}) {
  return html`<button class="button button--inline" data-key="${text}" type="button" aria-label="${text} ${name}"${
    opensDialog && html` aria-haspopup="dialog"`}${dataAttributes(data)}>${text}</button>`;
}

/* The names are written in the scripts of the portal and never come from data;
 * this stops a mistake. */
function dataAttributes(data) {
  return Object.entries(data).map(([name, value]) => {
    if (!/^[a-z]+(-[a-z]+)*$/.test(name)) throw new Error(`not a data attribute: ${name}`);
    return html` data-${name}="${value}"`;
  });
}


/* Numbers ================================================================= */

/** Returns "1 machine" or "3 machines". `many` is only needed where an "s" is not
 * enough: plural(2, 'person', 'people'). */
export function plural(count, one, many = `${one}s`) {
  return `${count} ${count === 1 ? one : many}`;
}


/* Time ==================================================================== */

const twoDigits = (number) => String(number).padStart(2, '0');

/** Returns a number of seconds as text: "03:57:41", and "2d 03:57:41" from one
 * day on. With short, hours and minutes only: "03:57". Use it for a time that
 * stands still; countdown() and elapsed() are for one that runs. */
export function duration(seconds, { short = false } = {}) {
  const left = Math.max(0, Math.floor(seconds));
  const days = Math.floor(left / 86_400);
  const parts = [Math.floor(left / 3600) % 24, Math.floor(left / 60) % 60];
  if (!short) parts.push(left % 60);
  return `${days ? `${days}d ` : ''}${parts.map(twoDigits).join(':')}`;
}

/** Returns a time that counts down to zero, for example how long a lab still
 * runs. Takes the seconds that are left, not the time of the end: the clock
 * of the person's computer may be wrong. What happens at zero is up to the
 * page; the portal decides when a lab ends.
 *
 * To correct a time that is on the page, write the new number into its
 * data-seconds-left (or data-seconds-since): tick() starts over from there. */
export function countdown(seconds, { short = false } = {}) {
  return html`<span role="timer" data-seconds-left="${seconds}" ${short && 'data-short'}>${
    duration(seconds, { short })}</span>`;
}

/** Whether a lab with so many seconds left "ends soon": in the last hour, when
 * its time can be extended. */
export function endsSoon(seconds) {
  return seconds > 0 && seconds < 3600;
}

/** Returns a time that counts up, for example how long a launch has been
 * running. `seconds` is how long it has been so far. */
export function elapsed(seconds) {
  return html`<span role="timer" data-seconds-since="${seconds}">${duration(seconds)}</span>`;
}

/* For each running time: the number it started from, and the moment on this
 * computer's clock at which it is or was at zero */
const starts = new WeakMap();

/** Writes the current value into every running time of the page. shell.js calls
 * it once per second; a page does not have to. */
export function tick() {
  const now = Date.now() / 1000;
  for (const timer of document.querySelectorAll('[data-seconds-left], [data-seconds-since]')) {
    const { secondsLeft, secondsSince } = timer.dataset;
    const from = secondsLeft ?? secondsSince;
    if (starts.get(timer)?.from !== from) {
      starts.set(timer, { from, zero: secondsLeft ? now + Number(from) : now - Number(from) });
    }
    const { zero } = starts.get(timer);
    const text = duration(secondsLeft ? zero - now : now - zero, { short: 'short' in timer.dataset });
    /* A short time changes once per minute, so most of the time there is
     * nothing to write. */
    if (timer.textContent !== text) timer.textContent = text;
  }
}


/* Copying ================================================================= */

/** Returns a small button that copies `text`. Put it into a .command, next to
 * the text. Do not use it for a secret, because the text is in the page: give
 * such a button its own handler, which calls copyText(). */
export function copyButton(text) {
  return rowButton('copy', text, { copy: text });
}

/* Timer that gives a button its word back, one per button */
const wordTimers = new WeakMap();

/** Copies `text` and says so on the button for two seconds. Use it when the
 * text has to be fetched first; copyButton() covers the rest. */
export async function copyText(text, button) {
  button.dataset.word ??= button.textContent;
  const done = await writeToClipboard(text);
  button.textContent = done ? 'copied' : 'not copied';
  announce(done ? 'Copied' : 'Could not copy. Select the text and copy it yourself.');
  clearTimeout(wordTimers.get(button));
  wordTimers.set(button, setTimeout(() => { button.textContent = button.dataset.word; }, 2000));
}

async function writeToClipboard(text) {
  /* Browsers offer the clipboard only over HTTPS and on localhost. */
  if (navigator.clipboard) {
    return navigator.clipboard.writeText(text).then(() => true, () => false);
  }
  const focused = document.activeElement;
  const field = document.createElement('textarea');
  field.value = text;
  field.className = 'visually-hidden';
  /* In an open dialog, nothing outside of it can be selected. */
  (topDialog() ?? document.body).append(field);
  try {
    field.select();
    return document.execCommand('copy');
  } catch {
    return false;
  } finally {
    field.remove();
    focused?.focus();
  }
}


/* Messages ================================================================ */

/* The word of each kind of message and its color. "connection" is for a missing
 * answer, which is no error, see connection.js. */
const NOTICES = {
  ok: ['done', 'ok'], warn: ['note', 'warn'], bad: ['error', 'bad'], connection: ['connection', 'warn'],
};

/** Returns the class for text of this kind that is not a notice, for example
 * next to a button: html`<p class="hint ${colorOf(kindOf(error))}">...` */
export function colorOf(kind) {
  return NOTICES[kind][1];
}

/** Returns a message with its word in front, for a place of its own such as the
 * space above a button. `content` is text or html`...`; `kind` as in notice(). */
export function noticeView(content, kind) {
  const [word, color] = NOTICES[kind];
  return html`<div class="notice"><span class="${color}">${word}</span><p class="prose">${content}</p></div>`;
}

/** Shows the answer to what the person just did, below the title of the page.
 * `kind` is ok, warn, bad or connection; kindOf() in connection.js chooses for
 * an error. It stays until the next one; notice('') removes
 * it. What a page shows all the time is not a notice: put it on the page. */
export function notice(text, kind = 'ok') {
  render(document.getElementById('notice'), text ? noticeView(text, kind) : html``);
}

/* The dialog on top of all others, if one is open */
function topDialog() {
  return [...document.querySelectorAll('dialog[open]')].at(-1);
}

/** Gives a dialog a place for announce(). dialog.js and shell.js call it for
 * every dialog they open. */
export function addLiveRegion(dialog) {
  if (dialog.querySelector('.js-announce')) return;
  const place = document.createElement('p');
  place.className = 'visually-hidden js-announce';
  place.setAttribute('role', 'status');
  dialog.append(place);
}

/** Lets a screen reader say something that others can see, for example that a
 * button now says "copied". While a dialog is open, the page behind it is
 * silent, so the dialog says it. */
export function announce(text) {
  const place = topDialog()?.querySelector('.js-announce') ?? document.getElementById('announce');
  place.textContent = text;
}
