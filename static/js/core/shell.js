/* Shell: what works on every signed-in page without a line of its own.
 *
 * templates/layout/page.html loads this file. It exports nothing: a page uses
 * it by writing one of these attributes into its markup.
 *
 *   data-shortcut="Enter"    a key for a link, a button or a field, see keys.js
 *   data-copy="text"         copies the text, see copyButton() in ui.js
 *   data-dialog="some-id"    opens the <dialog> with this id
 *   data-sign-out            signs out
 *
 * It also moves all running times and opens the menu of small screens. */

import { post } from './api.js';
import { shortcutOf } from './keys.js';
import { copyText, notice, tick } from './ui.js';


/* Keys ==================================================================== */

/* People who control the computer by voice, or who hit keys by accident, can
 * switch the keys off. The browser remembers it. */
const KEYS_SETTING = 'shortcuts';
const keysAreOn = () => localStorage.getItem(KEYS_SETTING) !== 'off';

function onKeyDown(event) {
  if (event.key === 'Escape') closeMenu();

  const key = shortcutOf(event, { isDialogOpen: document.querySelector('dialog[open]') !== null });
  if (!key || !keysAreOn()) return;

  /* A link works from the closed menu too; a button has to be in sight. */
  const target = [...document.querySelectorAll(`[data-shortcut="${key}"]`)]
    .find((element) => !element.disabled && (element.matches('a') || element.checkVisibility()));
  if (!target) return;

  event.preventDefault();
  if (target.matches('input')) target.select();
  else target.click();
}

const keysSwitch = document.getElementById('keys-switch');
keysSwitch.checked = keysAreOn();
keysSwitch.addEventListener('change', () => {
  localStorage.setItem(KEYS_SETTING, keysSwitch.checked ? 'on' : 'off');
});
document.addEventListener('keydown', onKeyDown);


/* Menu of small screens =================================================== */

const topbar = document.querySelector('.topbar');
const menuButton = topbar.querySelector('.topbar__menu');

function setMenu(isOpen) {
  menuButton.setAttribute('aria-expanded', String(isOpen));
}

function closeMenu() {
  if (menuButton.getAttribute('aria-expanded') !== 'true') return;
  if (document.getElementById('menu').contains(document.activeElement)) menuButton.focus();
  setMenu(false);
}

menuButton.addEventListener('click', () => {
  setMenu(menuButton.getAttribute('aria-expanded') !== 'true');
});

/* The Tab key has left the menu: it must not cover what comes next. */
document.addEventListener('focusin', (event) => {
  if (!topbar.contains(event.target)) setMenu(false);
});


/* Clicks ================================================================== */

async function signOut() {
  try {
    await post('/auth/logout');
    window.location.assign('/');
  } catch (error) {
    notice(error.message, 'bad');
  }
}

/* One listener for the whole page, so that it also covers what a page adds
 * later. */
document.addEventListener('click', (event) => {
  if (!topbar.contains(event.target)) closeMenu();

  const button = event.target.closest('[data-copy], [data-dialog], [data-sign-out]');
  if (!button) return;
  const { copy, dialog } = button.dataset;
  if (copy !== undefined) {
    copyText(copy, button);
  } else {
    closeMenu();
    if (dialog) document.getElementById(dialog).showModal();
    else signOut();
  }
});


/* Running times =========================================================== */

tick();
setInterval(tick, 1000);
