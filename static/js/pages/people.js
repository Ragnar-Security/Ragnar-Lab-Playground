/* Page /people: load the accounts, filter them, and manage one of them in a
 * dialog. The markup comes from views/people.js. */

import { get, post, put } from '../core/api.js';
import { kindOf, noAnswer } from '../core/connection.js';
import { confirmDialog, openDialog } from '../core/dialog.js';
import { html, render } from '../core/dom.js';
import { copyText, notice } from '../core/ui.js';
import { loadError, staleList, unconfirmed } from '../views/load_error.js';
import { accountChanges, peopleCounts, peopleTable, personView, resetLinkView } from '../views/people.js';

const place = document.getElementById('people');
const filter = document.getElementById('people-filter');
const counts = document.getElementById('people-counts');
const problemPlace = document.getElementById('people-problem');

let people = [];
let seenAt = null;   // when the accounts were last loaded

function show() {
  render(place, peopleTable(people, filter.value, new Date()));
}

async function fetchPeople() {
  return (await get('/admin/students/full')).students;
}

/* Returns whether the portal has answered. */
async function load() {
  try {
    people = await fetchPeople();
  } catch (error) {
    if (seenAt) render(problemPlace, staleList(error, seenAt));
    else render(place, loadError(error.message, kindOf(error)));
    return false;
  }
  seenAt = new Date();
  render(problemPlace, html``);
  counts.textContent = peopleCounts(people);
  show();
  return true;
}


/* Reset link ============================================================== */

/* The link works like a password, so it is only ever text inside this dialog.
 * The dialog deletes its content when it closes. It is never logged. */
async function createLink(dialog, person) {
  const isWanted = await confirmDialog({
    title: 'Create a reset link?',
    text: `Any earlier unused link for ${person.login_id} stops working.`,
    action: 'Create link',
  });
  if (!isWanted) return;

  const section = dialog.element.querySelector('[data-part="reset-link"]');
  await dialog.run(async () => {
    let answer;
    try {
      answer = await post(`/admin/students/${person.id}/reset-link`, {});
    } catch (error) {
      if (!error.lost) throw error;
      /* A new link retires the one that may have been made, so asking again
       * does no harm. */
      render(section, html`
        <p class="hint warn">${noAnswer()} A link may have been made, but it cannot be shown.</p>
        <p class="panel__section"><button class="button" type="button" data-part="create-link">Create a new link</button></p>`);
      return;
    }
    const link = new URL(answer.reset_url, window.location.origin).href;
    dialog.show(resetLinkView(link, answer.login_id, answer.expires_at));
    const field = dialog.element.querySelector('input[readonly]');
    field.focus();
    field.select();
  });
}

function listenForResetLink(dialog, person) {
  dialog.element.addEventListener('click', (event) => {
    const button = event.target.closest('[data-part="create-link"], [data-part="copy-link"]');
    if (!button) return;
    if (button.dataset.part === 'create-link') createLink(dialog, person);
    else copyText(dialog.element.querySelector('input[readonly]').value, button);
  });
}


/* Manage ================================================================== */

/* After a lost answer. Only what was sent counts: the rest of the account may
 * have been changed by somebody else. If it is not as sent, the portal may
 * still be at it, or somebody has changed it back, so that is never "no". */
async function isSaved(id, changes) {
  const now = (await fetchPeople()).find((one) => one.id === id);
  const isAsSent = now && Object.entries(changes).every(([name, value]) => now[name] === value);
  return isAsSent || null;
}

async function manage(person) {
  const isSelf = person.login_id === place.dataset.viewer;
  let isSent = false;
  const result = await openDialog({
    title: `Manage ${person.login_id}`,
    body: personView(person, isSelf),
    action: isSelf ? undefined : 'Save',
    send: (values) => {
      const changes = accountChanges(person, values);
      if (!Object.keys(changes).length) return null;
      isSent = true;
      return put(`/admin/students/${person.id}`, changes);
    },
    check: (values) => isSaved(person.id, accountChanges(person, values)),
    setup: (dialog) => listenForResetLink(dialog, person),
  });
  /* Nothing was sent: the table is still what the portal says, and the button
   * that opened the dialog keeps the focus. */
  if (!isSent) return;

  const hasAnswered = await load();
  if (result?.lost) {
    notice(...unconfirmed(hasAnswered, 'Check the account below before you change it again.'));
  } else if (result) {
    notice(`Saved ${person.login_id}.`);
  }
  place.querySelector(`[data-id="${person.id}"]`)?.focus();
}


/* Events ================================================================== */

place.addEventListener('click', (event) => {
  const button = event.target.closest('[data-action]');
  if (!button) return;
  if (button.dataset.action === 'retry') {
    load();
    return;
  }
  const person = people.find((one) => one.id === Number(button.dataset.id));
  if (person) manage(person);
});

problemPlace.addEventListener('click', async (event) => {
  if (!event.target.closest('[data-action="retry"]')) return;
  /* The button goes away with the sentence. */
  if (await load()) filter.focus();
});

filter.addEventListener('input', () => {
  if (people.length) show();
});

load();
