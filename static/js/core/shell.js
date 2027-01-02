/* Shell: what works on every signed-in page without a line of its own.
 *
 * templates/layout/page.html loads this file. It exports nothing: a page uses
 * it by writing one of these attributes into its markup.
 *
 *   data-shortcut="Enter"    a key for a link, a button or a field, see keys.js
 *                            ("?" needs no mark: it always opens the help)
 *   data-copy="text"         copies the text, see copyButton() in ui.js
 *   data-dialog="some-id"    opens the <dialog> with this id
 *   data-sign-out            signs out
 *
 * It also moves all running times and opens the menu of small screens. */

import { post } from './api.js';
import { kindOf } from './connection.js';
import { shortcutOf } from './keys.js';
import { addLiveRegion, copyText, notice, tick } from './ui.js';


/* Keys ==================================================================== */

/* People who control the computer by voice, or who hit keys by accident, can
 * switch the keys off. The browser remembers it. Where it may not, because
 * storage is blocked, the choice lasts as long as the page. */
const KEYS_SETTING = 'shortcuts';
let keysAreOn = true;
try {
  keysAreOn = localStorage.getItem(KEYS_SETTING) !== 'off';
} catch { /* Blocked: the keys are on. */ }

function switchKeys(on) {
  keysAreOn = on;
  try {
    localStorage.setItem(KEYS_SETTING, on ? 'on' : 'off');
  } catch { /* Blocked: this page still knows. */ }
}

function onKeyDown(event) {
  if (event.key === 'Escape') closeMenu();

  const key = shortcutOf(event, { isDialogOpen: document.querySelector('dialog[open]') !== null });
  if (!key || !keysAreOn) return;
  if (key === '?') {
    openFixedDialog('keys-help');
    return;
  }

  /* A link works from the closed menu too; a button has to be in sight. */
  const target = [...document.querySelectorAll(`[data-shortcut="${key}"]`)]
    .find((element) => !element.disabled && (element.matches('a') || element.checkVisibility()));
  if (!target) return;

  event.preventDefault();
  if (target.matches('input')) target.select();
  else target.click();
}

const keysSwitch = document.getElementById('keys-switch');
keysSwitch.checked = keysAreOn;
keysSwitch.addEventListener('change', () => switchKeys(keysSwitch.checked));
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

/* A dialog that is written into the page, for a text that is always the same */
function openFixedDialog(id) {
  const dialog = document.getElementById(id);
  closeMenu();
  addLiveRegion(dialog);
  dialog.showModal();
}

async function signOut() {
  try {
    await post('/auth/logout');
    window.location.assign('/');
  } catch (error) {
    closeMenu();
    notice(error.message, kindOf(error));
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
  } else if (dialog) {
    openFixedDialog(dialog);
  } else {
    signOut();
  }
});


/* Running times =========================================================== */

tick();
setInterval(tick, 1000);
