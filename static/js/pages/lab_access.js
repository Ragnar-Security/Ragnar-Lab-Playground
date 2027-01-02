/* Page /lab-access: who may launch which lab, one row per lab, and a dialog to
 * change it. The markup comes from views/lab_access.js.
 *
 * A change is one request, PUT /admin/assignments/lab, with the new list and the
 * list it was made from: the portal changes all of it or nothing, and nothing if
 * somebody else has been there meanwhile. A lab without chosen people is open to
 * everyone, so removing the last one is a question of its own. */

import { get, put } from '../core/api.js';
import { kindOf } from '../core/connection.js';
import { openDialog } from '../core/dialog.js';
import { html, render } from '../core/dom.js';
import { patch } from '../core/patch.js';
import { announce, notice } from '../core/ui.js';
import {
  accessChanges, accessDialog, accessRows, accessTable, everyoneQuestion, isClosed,
} from '../views/lab_access.js';
import { loadError, staleList, unconfirmed } from '../views/load_error.js';

const place = document.getElementById('access');
const filter = document.getElementById('access-filter');
const problemPlace = document.getElementById('access-problem');

let rows = [];
let students = [];
let seenAt = null;   // when the labs were last loaded

function show() {
  patch(place, accessTable(rows, filter.value));
}

async function fetchAssignments() {
  return (await get('/admin/assignments')).assignments;
}

/* Returns whether the portal has answered. */
async function load() {
  try {
    const [offer, assignments, people] = await Promise.all([
      get('/templates'), fetchAssignments(), get('/admin/students/full')]);
    students = people.students;
    rows = accessRows(offer.deployment_groups, assignments);
  } catch (error) {
    if (seenAt) render(problemPlace, staleList(error, seenAt));
    else render(place, loadError(error.message, kindOf(error)));
    return false;
  }
  seenAt = new Date();
  render(problemPlace, html``);
  show();
  return true;
}


/* Change ================================================================== */

/* The list of people is only for "chosen people", and it can be searched. */
function setUpDialog(dialog) {
  const people = dialog.element.querySelector('[data-part="people"]');
  const find = people.querySelector('[data-part="find"]');
  const showPeople = () => {
    people.hidden = !dialog.element.querySelector('input[name="open"][value="chosen"]').checked;
  };
  showPeople();
  dialog.element.addEventListener('change', (event) => {
    if (event.target.name === 'open') showPeople();
  });
  find.addEventListener('input', () => {
    const wanted = find.value.trim().toLowerCase();
    for (const item of people.querySelectorAll('[data-name]')) {
      item.hidden = !item.dataset.name.includes(wanted);
    }
  });
  /* Enter while searching is not "Save". */
  find.addEventListener('keydown', (event) => {
    if (event.key === 'Enter') event.preventDefault();
  });
}

/* After a lost answer: true if the list is as it was sent, otherwise unknown. */
async function isNow(lab, assigned) {
  const now = new Set((await fetchAssignments())
    .filter((one) => one.deployment_group_name === lab).map((one) => one.user_login_id));
  return (now.size === assigned.length && assigned.every((login) => now.has(login))) || null;
}

async function change(row, note) {
  let isSent = false;
  let isForEveryone = false;
  let isStale = false;

  /* Sends the new list, or finds that the one it was made from is old. */
  const replace = async (assigned, more) => {
    isSent = true;
    const expected = row.chosen.map((one) => one.login_id);
    try {
      await put('/admin/assignments/lab', { lab: row.name, expected, assigned, ...more });
    } catch (error) {
      if (error.status !== 409) throw error;
      isStale = true;
    }
  };

  let result = await openDialog({
    title: `Who can launch ${row.name}?`,
    body: accessDialog(row, students, note),
    action: 'Save',
    setup: setUpDialog,
    send: async (values) => {
      const changes = accessChanges(row, values);
      if (changes.mode === 'nobody') throw new Error('Choose at least one person, or choose everyone.');
      isForEveryone = changes.mode === 'everyone';
      if (changes.mode === 'chosen') await replace(changes.assigned);
    },
    check: (values) => isNow(row.name, accessChanges(row, values).assigned),
  });
  if (result && isForEveryone) {
    const { title, text, action } = everyoneQuestion(row);
    result = await openDialog({
      title,
      action,
      body: html`<p class="prose">${text}</p>`,
      send: () => replace([], { open_to_everyone: true }),
      check: () => isNow(row.name, []),
    });
  }
  if (!result) return;
  if (!isSent) {
    notice('Nothing was changed.', 'warn');
    return;
  }

  const hasAnswered = await load();
  if (isStale) {
    /* Without a new list there is nothing to choose from. */
    const now = hasAnswered && rows.find((one) => one.name === row.name);
    const words = 'Somebody else has changed this meanwhile. Nothing of yours was saved.';
    if (now) change(now, `${words} This is the list now.`);
    else notice(words, 'warn');
    return;
  }
  if (result.lost) {
    notice(...unconfirmed(hasAnswered, 'Check the lab below before you change it again.'));
  } else {
    notice(isClosed(row) ? `Saved the assignments of ${row.name}.` : `Saved who can launch ${row.name}.`);
  }
  [...place.querySelectorAll('[data-lab]')].find((button) => button.dataset.lab === row.name)?.focus();
}


/* Events ================================================================== */

place.addEventListener('click', (event) => {
  const button = event.target.closest('[data-action]');
  if (!button) return;
  if (button.dataset.action === 'retry') {
    load();
    return;
  }
  const row = rows.find((one) => one.name === button.dataset.lab);
  if (row) change(row);
});

problemPlace.addEventListener('click', async (event) => {
  if (!event.target.closest('[data-action="retry"]')) return;
  /* The button goes away with the sentence. */
  if (await load()) filter.focus();
});

filter.addEventListener('input', () => {
  show();
  announce(`${place.querySelectorAll('tbody tr').length} labs listed`);
});

load();
