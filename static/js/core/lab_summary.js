/* The short sentence about a person's labs in the status bar.
 *
 * templates/partials/statusbar.html writes it when a page opens. A page that
 * loads the person's labs again, because one was launched, extended or
 * destroyed, calls showLabSummary() with them, so that the bar stays true. */

import { html, render } from './dom.js';
import { countdown, endsSoon, plural } from './ui.js';

/** Returns the sentence for the answer of GET /api/labs (scope=mine). Counts
 * launches, like _lab_summary() in app/page_context.py, and leaves out a game
 * and labs that are being removed. */
export function labSummary(labs) {
  const running = labs.filter((lab) => lab.seconds_left > 0
    && !lab.until_game_ends && lab.state !== 'being_removed'
    && !lab.notices.some((notice) => notice.kind === 'replaced'));
  if (!running.length) return html`no labs`;
  const count = new Set(running.map((lab) => lab.launch)).size;
  const left = Math.min(...running.map((lab) => lab.seconds_left));
  return html`${plural(count, 'lab')}, next ends in
    <span class="${endsSoon(left) && 'warn'}">${countdown(left, { short: true })}</span>`;
}

/** Writes the sentence into the status bar. */
export function showLabSummary(labs) {
  render(document.getElementById('lab-summary'), labSummary(labs));
}
