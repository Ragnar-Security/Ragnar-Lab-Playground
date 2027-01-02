/* What a page says when the portal could not be asked: in the place of a part
 * that never loaded, above a list that could not be loaded again, and after a
 * change whose answer got lost. The page listens for data-action="retry" and
 * loads again; nothing here retries by itself. The words for a missing answer
 * and their colors are those of core/connection.js. */

import { clockTime, kindOf, noAnswer } from '../core/connection.js';
import { html } from '../core/dom.js';
import { colorOf, noticeView } from '../core/ui.js';

/** `kind` is what kindOf() in core/connection.js says about the error. */
export function loadError(message, kind = 'bad') {
  return html`
    <div class="panel__body">
      <p class="prose ${colorOf(kind)}">${message}</p>
      <p class="panel__section"><button class="button" type="button" data-action="retry">Try again</button></p>
    </div>`;
}

/** The line above a list that could not be loaded again: the old one stays, and
 * this says from when it is. `seenAt` is the Date of the last answer. */
export function staleList(error, seenAt) {
  const why = error.lost ? noAnswer() : error.message;
  return noticeView(html`${why} What you see was last seen at ${clockTime(seenAt)}.
    <button class="button button--inline" type="button" data-action="retry">Try again</button>`,
  kindOf(error));
}

/** What notice() says about a change whose answer got lost: [sentence, kind].
 * `hasAnswered` is true if the portal has answered a question since, so that
 * only what became of the change is unknown. `advice` says what the person can
 * do about it. */
export function unconfirmed(hasAnswered, advice) {
  return hasAnswered
    ? [`The portal did not confirm the change. ${advice}`, 'warn']
    : [`${noAnswer()} The change may have been made. ${advice}`, 'connection'];
}
