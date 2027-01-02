/* What a part of a page shows when it could not be loaded. The page listens for
 * data-action="retry" and loads again; nothing retries by itself. */

import { html } from '../core/dom.js';

export function loadError(message) {
  return html`
    <div class="panel__body">
      <p class="prose bad">${message}</p>
      <p class="panel__section"><button class="button" type="button" data-action="retry">Try again</button></p>
    </div>`;
}
