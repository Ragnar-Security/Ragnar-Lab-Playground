/* Page /vpn: shows and copies the command that holds the person's own VPN key.
 *
 * The key works like a password. It is fetched only when somebody presses a
 * button, it is never kept or logged, and it leaves the page again with
 * "hide". */

import { get } from '../core/api.js';
import { copyText } from '../core/ui.js';

const command = document.getElementById('vpn-join');
const keyPlace = command.querySelector('[data-part="key"]');
const showButton = command.querySelector('[data-part="show"]');
const copyButton = command.querySelector('[data-part="copy"]');
const problem = document.getElementById('vpn-problem');

const HIDDEN = keyPlace.textContent;

/* Returns the key, or null after saying why there is none. */
async function fetchKey() {
  problem.textContent = '';
  try {
    const { user } = await get('/auth/me');
    if (user.headscale_key) return user.headscale_key;
    problem.textContent = 'Your account has no key any more. Ask your instructor.';
  } catch (error) {
    problem.textContent = error.message;
  }
  return null;
}

let isShown = false;

/* Shows the key, or hides it if `key` is null. */
function showKey(key) {
  isShown = key !== null;
  keyPlace.textContent = key ?? HIDDEN;
  keyPlace.classList.toggle('weak', !isShown);
  showButton.textContent = isShown ? 'hide' : 'show';
  showButton.setAttribute('aria-label', `${showButton.textContent} the key`);
}

showButton.addEventListener('click', async () => showKey(isShown ? null : await fetchKey()));

copyButton.addEventListener('click', async () => {
  const key = await fetchKey();
  if (!key) return;
  const [before, after] = [keyPlace.previousSibling, keyPlace.nextSibling].map((text) => text.data);
  copyText(`${before}${key}${after}`, copyButton);
});

/* A page that comes back with the Back button must not show it again. */
window.addEventListener('pagehide', () => showKey(null));
