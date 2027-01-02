/* Page /access: who may launch which lab, one row per lab, and a dialog to
 * change it. The markup comes from views/access.js.
 *
 * A lab without chosen people is open to everyone, so a change must never leave
 * it without any by accident: people are added before others are removed, and
 * "everyone" is a question of its own. */

import { del, get, post } from '../core/api.js';
import { openDialog } from '../core/dialog.js';
import { html, render } from '../core/dom.js';
import { patch } from '../core/patch.js';
import { announce, notice } from '../core/ui.js';
import { accessChanges, accessDialog, accessRows, accessTable } from '../views/access.js';
import { loadError } from '../views/load_error.js';

const place = document.getElementById('access');
const filter = document.getElementById('access-filter');

let rows = [];
let students = [];

function show() {
  patch(place, accessTable(rows, filter.value));
}

async function fetchAssignments() {
  return (await get('/admin/assignments')).assignments;
}

async function load() {
  try {
    const [offer, assignments, people, groups] = await Promise.all([
      get('/templates'), fetchAssignments(), get('/admin/students'), get('/admin/groups')]);
    students = people.students;
    rows = accessRows(offer.deployment_groups, assignments, students, groups.groups);
  } catch (error) {
    render(place, loadError(error.message));
    return;
  }
  show();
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

async function removeAssignment(id) {
  try {
    await del(`/admin/assignments/${id}`);
  } catch (error) {
    /* Somebody else has removed it already. */
    if (error.status !== 404) throw error;
  }
}

async function apply(lab, { add, remove }) {
  if (add.length) {
    await post('/admin/assignments/bulk', { user_ids: add, deployment_group_names: [lab] });
  }
  for (const id of remove) await removeAssignment(id);
}

/* After a lost answer: true if all of it is as sent, otherwise unknown. */
async function isApplied(lab, { add, remove }) {
  const now = await fetchAssignments();
  const chosen = new Set(now.filter((one) => one.deployment_group_name === lab).map((one) => one.user_id));
  const ids = new Set(now.map((one) => one.id));
  return (add.every((user) => chosen.has(user)) && remove.every((id) => !ids.has(id))) || null;
}

async function openToEveryone(row) {
  const count = `${row.chosen.length} chosen ${row.chosen.length === 1 ? 'person' : 'people'}`;
  const everyone = row.kind === 'group' ? 'Everyone in a group' : 'Everyone';
  return openDialog({
    title: 'Open it to everyone?',
    body: html`<p class="prose">${everyone} can launch ${row.name} again. The list of ${count} is removed.</p>`,
    action: 'Open to everyone',
    send: () => post('/admin/assignments/clear', { deployment_group_name: row.name }),
    check: async () => !(await fetchAssignments())
      .some((one) => one.deployment_group_name === row.name) || null,
  });
}

async function change(row) {
  let isSent = false;
  let isForEveryone = false;
  let result = await openDialog({
    title: `Who can launch ${row.name}?`,
    body: accessDialog(row, students),
    action: 'Save',
    setup: setUpDialog,
    send: async (values) => {
      const changes = accessChanges(row, values);
      if (changes.mode === 'nobody') throw new Error('Choose at least one person, or choose everyone.');
      isForEveryone = changes.mode === 'everyone';
      if (changes.mode !== 'chosen') return;
      isSent = true;
      await apply(row.name, changes);
    },
    check: (values) => isApplied(row.name, accessChanges(row, values)),
  });
  if (result && isForEveryone) {
    result = await openToEveryone(row);
    isSent = result !== null;
  }
  if (!isSent) {
    if (result && !isForEveryone) notice('Nothing was changed.', 'warn');
    return;
  }

  await load();
  if (result?.lost) {
    notice('The portal did not confirm the change. Check the lab below before you change it again.', 'warn');
  } else if (result) {
    notice(`Saved who can launch ${row.name}.`);
  } else {
    /* Refused, and then cancelled. A part of it may have been saved before. */
    notice('Not all of the change was saved. Check the lab below.', 'warn');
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

filter.addEventListener('input', () => {
  show();
  announce(`${place.querySelectorAll('tbody tr').length} labs listed`);
});

load();
