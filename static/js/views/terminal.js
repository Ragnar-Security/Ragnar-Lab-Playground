/* Terminal: everything that has happened to one lab, as a text that only grows.
 *
 * The portal sends finished lines and numbers them. This shows them in that
 * order and adds nothing, so a line that somebody has read never changes, moves
 * or disappears, also not after a reload or on another device.
 *
 *     11:22  student $ launch Pivot Lab
 *     00:02  [ .. ]  create web01 and start it
 *     01:28  [ ok ]  web01 runs
 *
 * What somebody did stands behind a prompt, with the time of day. Below it is
 * what came of it, with the time since then. pages/terminals.js keeps the lines,
 * follows the end of the text and listens to the two buttons. */

import { clockTime } from '../core/connection.js';
import { html } from '../core/dom.js';
import { duration } from '../core/ui.js';

/* For each kind of line: its mark, the color of that, and the word that a screen
 * reader says for it */
const MARKS = {
  begin: ['[ .. ]', 'soft', 'begins'],
  ok: ['[ ok ]', 'ok', 'done'],
  fail: ['[fail]', 'bad', 'failed'],
  unclear: ['[ ?? ]', 'warn', 'not clear'],
  note: ['[info]', 'soft', 'note'],
  /* Written by the page, never by the portal: no answer comes */
  connection: ['[wait]', 'warn', 'connection'],
};

/* Who did it, if that is not for this person to know */
const SOMEBODY = 'someone';

/* As wide as "00:02", for a line that is not a part of an action */
const NO_TIME = '     ';

/* 72 seconds are "01:12", and an hour more is "01:01:12". */
function shortTime(seconds) {
  return duration(seconds).replace(/^00:/, '');
}

/* When the lab ends. The day is only there if it is another one than that of the
 * line. It does not depend on today, or the text would change overnight. */
function endTime(until, at) {
  const [end, written] = [new Date(until), new Date(at)];
  const isSameDay = end.toDateString() === written.toDateString();
  const day = end.toLocaleDateString('en-US', { month: 'short', day: 'numeric' });
  return isSameDay ? clockTime(end) : `${day}, ${clockTime(end)}`;
}

/* A name from the lab catalog cannot begin a line of its own. */
function oneLine(text) {
  return text.replace(/[\s\p{Cc}]+/gu, ' ');
}

/* The text of the element is the line as people copy it, so there is nothing in
 * it, not even a space, that is not a part of the line. Only the columns in front
 * of the text have more than one space in a row. */
function lineView({ key, kind, at, seconds, who, text, until }) {
  if (kind === 'prompt') {
    return html`<div class="terminal__line terminal__line--prompt" data-key="${key}"><span class="terminal__columns"><time>${
      clockTime(new Date(at))}</time>  </span><span class="soft">${oneLine(who ?? SOMEBODY)} $</span> ${oneLine(text)}</div>`;
  }
  const [mark, color, word] = MARKS[kind] ?? MARKS.note;
  const time = seconds === null || seconds === undefined ? NO_TIME : html`<time>${shortTime(seconds)}</time>`;
  return html`<div class="terminal__line" data-key="${key}"><span class="terminal__columns">${time}  <span class="${
    color}" role="img" aria-label="${word}:">${mark}</span>  </span>${oneLine(text)}${until && ` until ${endTime(until, at)}`}</div>`;
}

/** Returns the terminal of one lab. Options:
 *
 * - id      the id of the terminal
 * - lab     the name of the lab, for screen readers
 * - lines   the lines as the portal sends them, each with a `key` that no other
 *           line of this terminal has
 * - isBusy  true while something runs: then the last line has the cursor
 * - report  for something that did not work: a first line for the text that
 *           "copy report" copies, which says what it is about */
export function terminalView({ id, lab, lines, isBusy = false, report = null }) {
  return html`
    <div class="terminal${isBusy && ' terminal--busy'}" data-key="terminal" data-terminal="${id}">
      <div class="terminal__bar">
        <span>terminal</span>
        <div class="actions">
          <button class="button button--inline terminal__end" type="button" data-key="end" data-action="terminal-end"
            aria-label="to the end of the terminal of ${lab}">to the end</button>
          <button class="button button--inline" type="button" data-key="${report ? 'report' : 'copy'}" data-action="terminal-copy"
            ${report && html`data-report="${oneLine(report)}"`} aria-label="${
              report ? 'copy report' : 'copy'} of what happened to ${lab}">${report ? 'copy report' : 'copy'}</button>
        </div>
      </div>
      <div class="terminal__lines" role="log" tabindex="0" aria-label="What happened to ${lab}">${
        lines.map(lineView)}</div>
    </div>`;
}
