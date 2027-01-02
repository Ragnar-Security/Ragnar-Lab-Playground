/* Page /vpn: shows and copies the command that holds the person's own VPN key.
 *
 * The key works like a password. It is fetched only when somebody presses a
 * button, it is never kept or logged, and it leaves the page again with "hide"
 * and when the page is left. There is one request at a time, and an answer that
 * comes after that is thrown away. */

import { get, isCancelled } from '../core/api.js';
import { kindOf } from '../core/connection.js';
import { copyText } from '../core/ui.js';
import { shellQuote } from '../views/shell.js';

const command = document.getElementById('vpn-join');
const keyPlace = command.querySelector('[data-part="key"]');
const showButton = command.querySelector('[data-part="show"]');
const copyButton = command.querySelector('[data-part="copy"]');
const problemPlace = document.getElementById('vpn-problem');

const HIDDEN = keyPlace.textContent;

let request = null;
let isShown = false;

function say(text, color = 'bad') {
  problemPlace.textContent = text;
  problemPlace.className = `hint ${color}`;
}

/* Calls `use` with the key as it stands in the command. */
async function withKey(use) {
  if (request) return;
  const mine = new AbortController();
  request = mine;
  say('');
  try {
    const { user } = await get('/auth/me', { signal: mine.signal });
    const word = user.headscale_key && shellQuote(user.headscale_key);
    if (word) use(word);
    else say('Your account has no key that works. Ask your instructor.');
  } catch (error) {
    if (!isCancelled(error)) say(error.message, kindOf(error) === 'bad' ? 'bad' : 'warn');
  } finally {
    if (request === mine) request = null;
  }
}

/* Shows the key, or hides it if `word` is null. */
function showKey(word) {
  isShown = word !== null;
  keyPlace.textContent = word ?? HIDDEN;
  keyPlace.classList.toggle('weak', !isShown);
  showButton.textContent = isShown ? 'hide' : 'show';
  showButton.setAttribute('aria-label', `${showButton.textContent} the key`);
}

function hide() {
  request?.abort();
  request = null;
  showKey(null);
}

showButton.addEventListener('click', () => {
  if (isShown) hide();
  else withKey(showKey);
});

copyButton.addEventListener('click', () => withKey((word) => {
  const [before, after] = [keyPlace.previousSibling, keyPlace.nextSibling].map((text) => text.data);
  copyText(`${before}${word}${after}`, copyButton);
}));

/* The Back button can bring this page back as it was left. */
window.addEventListener('pagehide', hide);
