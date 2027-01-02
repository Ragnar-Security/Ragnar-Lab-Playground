/* What a part of a page shows when it could not be loaded. The page listens for
 * data-action="retry" and loads again; nothing retries by itself. */

import { html } from '../core/dom.js';

/** `kind` is what kindOf() in core/connection.js says about the error. */
export function loadError(message, kind = 'bad') {
  return html`
    <div class="panel__body">
      <p class="prose ${kind === 'bad' ? 'bad' : 'warn'}">${message}</p>
      <p class="panel__section"><button class="button" type="button" data-action="retry">Try again</button></p>
    </div>`;
}
