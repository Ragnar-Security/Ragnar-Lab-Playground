/* Page /groups: the list of groups at the left, the chosen one with its members
 * at the right, and the YAML plan above both. The markup comes from
 * views/groups.js.
 *
 * The chosen group is in the address (/groups#group=7), so that the Back button
 * leads from a group to the list on small screens. */

import { del, get, post, put } from '../core/api.js';
import { kindOf, noAnswer } from '../core/connection.js';
import { formDialog, openDialog } from '../core/dialog.js';
import { html, render } from '../core/dom.js';
import { announce, colorOf, notice } from '../core/ui.js';
import {
  destroyText, editFields, groupChanges, groupFacts, groupList, isSamePlan, memberTable, planView,
} from '../views/groups.js';
import { loadError, staleList, unconfirmed } from '../views/load_error.js';

const place = document.getElementById('groups');
const planPlace = document.getElementById('plan');
const problemPlace = document.getElementById('groups-problem');
/* Kept between two states of the page: the list with details, or a sentence */
const layout = document.getElementById('groups-layout').content.firstElementChild;

const listPlace = layout.querySelector('[data-part="list"]');
const titlePlace = layout.querySelector('#group-title');
const detailActions = layout.querySelector('[data-part="actions"]');
const factsPlace = layout.querySelector('[data-part="facts"]');
const membersPlace = layout.querySelector('[data-part="members"]');
const addForm = layout.querySelector('form');
const addError = layout.querySelector('[data-part="add-error"]');

let groups = [];
let shownId = null;   // the group in the details
let shown = null;     // its {group, members}, once loaded
let loads = 0;        // answers of an earlier choice are thrown away
let seenAt = null;        // when the list of groups was last loaded
let detailSeenAt = null;  // and the group in the details
const adding = new Set();   // groups that a person is being added to


/* Loading ================================================================= */

async function fetchGroups() {
  return (await get('/admin/groups')).groups;
}

function idFromAddress() {
  const id = Number(new URLSearchParams(window.location.hash.slice(1)).get('group'));
  return groups.some((group) => group.id === id) ? id : null;
}

/* The one "add" button stands for the chosen group. */
function showAddState() {
  addForm.querySelector('button').disabled = adding.has(shownId);
}

function markChosen() {
  for (const button of listPlace.querySelectorAll('[data-group]')) {
    if (Number(button.dataset.group) === shownId) button.setAttribute('aria-current', 'true');
    else button.removeAttribute('aria-current');
  }
}

function showDetail() {
  const { group, members } = shown;
  titlePlace.textContent = group.display_name;
  detailActions.hidden = false;
  addForm.parentElement.hidden = false;
  render(factsPlace, groupFacts(group));
  render(membersPlace, memberTable(members));
}

async function loadDetail() {
  loads += 1;
  const ticket = loads;
  try {
    const [{ group }, { members }] = await Promise.all([
      get(`/admin/groups/${shownId}`), get(`/admin/groups/${shownId}/members`)]);
    if (ticket !== loads) return;
    shown = { group, members };
    detailSeenAt = new Date();
    render(problemPlace, html``);
    showDetail();
  } catch (error) {
    if (ticket !== loads) return;
    /* What is there stays; another group has nothing to show yet. */
    if (shown) {
      render(problemPlace, staleList(error, detailSeenAt));
      return;
    }
    detailActions.hidden = true;
    addForm.parentElement.hidden = true;
    render(factsPlace, html``);
    render(membersPlace, loadError(error.message, kindOf(error)));
  }
}

/* Shows the group of the address. Without one, the details keep their group or
 * take the first; on a small screen only the list is visible then. */
function choose() {
  if (!groups.length) return;
  const fromAddress = idFromAddress();
  layout.classList.toggle('is-open', fromAddress !== null);
  const id = fromAddress
    ?? (groups.some((group) => group.id === shownId) ? shownId : groups[0].id);
  if (id !== shownId) {
    shownId = id;
    shown = null;
    titlePlace.textContent = groups.find((group) => group.id === id).display_name;
    detailActions.hidden = true;
    addForm.parentElement.hidden = true;
    addForm.reset();
    addError.textContent = '';
    showAddState();
    render(factsPlace, html`<p class="weak">Loading.</p>`);
    render(membersPlace, html``);
    loadDetail();
  }
  markChosen();
}

/* Loads the list and the details of the chosen group again. Returns whether the
 * portal has answered with the list. */
async function reload() {
  try {
    groups = await fetchGroups();
  } catch (error) {
    if (seenAt) render(problemPlace, staleList(error, seenAt));
    else render(place, loadError(error.message, kindOf(error)));
    return false;
  }
  seenAt = new Date();
  render(problemPlace, html``);
  if (!groups.length) {
    shownId = null;
    shown = null;
    render(place, html`<section class="panel"><p class="panel__body prose">There are no groups yet.</p></section>`);
    return true;
  }
  if (!layout.isConnected) place.replaceChildren(layout);
  render(listPlace, groupList(groups, shownId));
  /* The address may name a group that is gone. */
  if (window.location.hash && idFromAddress() === null) {
    window.history.replaceState(null, '', window.location.pathname);
  }
  const before = shownId;
  choose();
  /* choose() loads another group by itself; the same one is loaded here. */
  if (shownId === before) await loadDetail();
  return true;
}


/* Create and edit ========================================================= */

async function newGroup() {
  const findGroup = async (slug) => (await fetchGroups()).find((group) => group.name === slug);
  const result = await formDialog({
    title: 'New group',
    action: 'Create',
    fields: [
      {
        name: 'name',
        label: 'slug',
        required: true,
        hint: 'Lowercase letters, digits and dashes. It is part of every machine name and cannot be changed.',
        attributes: { pattern: '[a-z0-9\\-]+', maxlength: 100, autocomplete: 'off', autocapitalize: 'none', spellcheck: 'false' },
      },
      {
        name: 'display_name',
        label: 'name',
        hint: 'Leave empty to use the slug.',
        attributes: { maxlength: 255, autocomplete: 'off' },
      },
    ],
    send: (values) => post('/admin/groups',
      { name: values.name.trim(), display_name: values.display_name.trim() || values.name.trim() }),
    check: async (values) => Boolean(await findGroup(values.name.trim())),
  });
  if (!result) return;

  const slug = result.values.name.trim();
  const hasAnswered = await reload();
  const made = groups.find((group) => group.name === slug);
  if (made) {
    window.location.hash = `group=${made.id}`;
    notice(`Group ${made.display_name} created.`);
  } else if (result.lost) {
    notice(...unconfirmed(hasAnswered, 'Look whether the group is listed before you create it again.'));
  } else {
    notice(`Group ${slug} created.`);
  }
}

async function editGroup(group) {
  let before = {};    // what the fields showed when the dialog opened
  let isSent = false;
  const result = await formDialog({
    title: `Edit ${group.display_name}`,
    text: `The slug ${group.name} is permanent: it is part of every machine name.`,
    action: 'Save',
    fields: editFields(group),
    setup: (dialog) => {
      const { elements } = dialog.element.querySelector('form');
      before = Object.fromEntries([...elements].filter((field) => field.name)
        .map((field) => [field.name, field.value]));
    },
    send: (values) => {
      const changes = groupChanges(before, values);
      if (!Object.keys(changes).length) return null;
      isSent = true;
      return put(`/admin/groups/${group.id}`, changes);
    },
  });
  if (!result) return;
  if (!isSent) {
    notice('Nothing was changed.', 'warn');
    return;
  }

  const hasAnswered = await reload();
  if (result.lost) notice(...unconfirmed(hasAnswered, 'Check the group before you change it again.'));
  else notice('Saved.');
}


/* Delete ================================================================== */

/* After a lost answer. A group that is still there may still be being deleted,
 * so this is never "no". */
async function isGone(id) {
  try {
    await get(`/admin/groups/${id}`);
  } catch (error) {
    if (error.status === 404) return true;
    throw error;
  }
  return null;
}

async function deleteGroup(group) {
  const url = `/admin/groups/${group.id}`;
  let isSent = false;
  let refusal = null;   // the portal's count of the machines in the way
  let result = await openDialog({
    title: 'Delete this group?',
    body: html`<p class="prose">${group.display_name} (${group.name}) is deleted. Its members are then in no group.</p>`,
    action: 'Delete',
    danger: true,
    send: async () => {
      isSent = true;
      try {
        return await del(url);
      } catch (error) {
        if (error.status !== 409 || error.body?.active_vm_count === undefined) throw error;
        refusal = error.body;
        return null;
      }
    },
    check: () => isGone(group.id),
  });
  let failure = '';     // why the machines were not all destroyed
  if (result && refusal) {
    result = await openDialog({
      title: 'Destroy its machines too?',
      body: html`<p class="prose">${destroyText(group, refusal)}</p>`,
      action: 'Destroy and delete',
      danger: true,
      send: async () => {
        try {
          return await del(`${url}?confirm_destroy=1`);
        } catch (error) {
          if (error.lost || error.unsent) throw error;
          /* Some machines may be gone now, so the count above is no longer
           * true. The dialog closes, and deleting starts again from the top. */
          failure = error.message;
          return null;
        }
      },
      check: () => isGone(group.id),
    });
  }
  if (!isSent) return;

  /* Also after a refusal: machines may have been destroyed on the way. */
  const hasAnswered = await reload();
  const isDeleted = hasAnswered
    ? !groups.some((one) => one.id === group.id)
    : Boolean(result && !result.lost && !failure);
  if (failure) {
    notice(failure, 'bad');
    titlePlace.focus();
  } else if (isDeleted) {
    notice(`Group ${group.display_name} deleted.`);
    /* The button that was pressed went away with the group: on to the next
     * one, to the list on a small screen, or to "New group". */
    [titlePlace, listPlace.querySelector('[data-group]'), document.querySelector('[data-action="new"]')]
      .find((element) => element?.checkVisibility()).focus();
  } else if (result?.lost) {
    notice(...unconfirmed(hasAnswered, 'The group is still listed and may still be being deleted.'));
  }
}


/* Members ================================================================= */

/* The answer belongs to the group that was chosen when the form was sent. By
 * then another one may be open, with something else typed into the field. */
async function addMember(event) {
  event.preventDefault();
  const id = shownId;
  const login = addForm.elements.login_id.value.trim().toLowerCase();
  if (!login || adding.has(id)) return;

  const name = titlePlace.textContent;
  adding.add(id);
  showAddState();
  addError.textContent = '';
  let problem = null;
  try {
    await post(`/admin/groups/${id}/members`, { login_id: login });
    announce(`Added ${login} to ${name}`);
  } catch (error) {
    problem = error;
  }
  adding.delete(id);
  showAddState();

  if (problem && shownId === id) {
    addError.className = `hint ${colorOf(kindOf(problem))}`;
    addError.textContent = problem.message;
  } else if (problem) notice(`Adding ${login} to ${name}: ${problem.message}`, kindOf(problem));
  else if (shownId === id && addForm.elements.login_id.value.trim().toLowerCase() === login) addForm.reset();
  /* A refusal changed nothing. */
  if (problem && !problem.lost) return;

  await reload();
  if (shownId === id) addForm.elements.login_id.focus();
}

async function removeMember(userId) {
  const { group, members } = shown;
  const member = members.find((one) => one.user_id === userId);
  const url = `/admin/groups/${group.id}/members/${userId}`;
  const isRemoved = async () => !(await get(`/admin/groups/${group.id}/members`)).members
    .some((one) => one.user_id === userId);

  let isLost = false;
  try {
    await del(url);
    announce(`Removed ${member.user_login_id}`);
  } catch (error) {
    if (error.status === 409 && error.body?.active_vm_count !== undefined) {
      const count = error.body.active_vm_count;
      const result = await openDialog({
        title: `Remove ${member.user_login_id}?`,
        body: html`<p class="prose">${member.user_login_id} can then no longer reach the ${count === 1 ? 'machine' : `${count} machines`} of ${group.display_name}.</p>`,
        action: 'Remove',
        danger: true,
        send: () => del(`${url}?confirm_revoke=1`),
        check: isRemoved,
      });
      if (!result) return;
      isLost = result.lost;
    } else if (error.lost) {
      isLost = true;
    } else {
      notice(error.message, kindOf(error));
      /* Nothing was sent, so there is nothing to look at again. */
      if (error.unsent) return;
    }
  }
  const hasAnswered = await reload();
  if (isLost) notice(...unconfirmed(hasAnswered, 'Check the members below.'));
  /* The button that was pressed is gone with its row. */
  titlePlace.focus();
}


/* YAML ==================================================================== */

let plan = null;      // what the portal would do with the file
let planFile = null;

function discardPlan() {
  plan = null;
  planFile = null;
  planPlace.hidden = true;
  planPlace.replaceChildren();
  /* The button that was pressed is gone with the plan. */
  document.querySelector('[data-action="upload"]').focus();
}

function previewFile(file) {
  const data = new FormData();
  data.append('file', file);
  return post('/admin/groups/yaml/preview', data);
}

function showPlan(newPlan, file) {
  plan = newPlan;
  planFile = file;
  render(planPlace, planView(plan, file.name));
  planPlace.hidden = false;
}

async function upload() {
  await formDialog({
    title: 'Upload YAML',
    text: 'A file with the groups as they should be. Nothing changes until you apply the plan.',
    action: 'Preview',
    fields: [{ name: 'file', label: 'file', type: 'file', required: true, attributes: { accept: '.yaml,.yml' } }],
    send: async (values) => showPlan(await previewFile(values.file), values.file),
    /* A preview changes nothing, so it can always be asked again. */
    check: () => false,
  });
  if (plan) announce('The plan is shown below the title of the page');
}

/* The portal works the plan out again when it applies it, from the groups as
 * they are then. So it is asked for once more first, and if anything differs,
 * the new plan is shown and has to be confirmed again. A change made between
 * that question and the apply itself is still applied unseen: only the portal
 * could close that gap. */
async function applyPlan() {
  const approved = plan;
  const file = planFile;
  let newer = null;
  const { groups_to_add: adds, groups_to_update: updates } = approved.diff;
  const result = await openDialog({
    title: 'Apply this plan?',
    body: html`<p class="prose">${adds.length} added, ${updates.length} updated. Members of these groups become exactly the ones in the file.</p>`,
    action: 'Apply',
    send: async () => {
      let now;
      try {
        now = await previewFile(file);
      } catch (error) {
        /* Not "may have worked": nothing was to be changed yet. */
        if (!error.lost && !error.unsent) throw error;
        throw Object.assign(new Error(`${noAnswer()} Nothing was applied.`), { unsent: true });
      }
      if (!isSamePlan(approved, now)) {
        newer = now;
        return null;
      }
      const data = new FormData();
      data.append('file', file);
      data.append('plan_token', now.plan_token);
      try {
        return await post('/admin/groups/yaml/apply', data);
      } catch (error) {
        /* The portal checks the file again and may find new errors. */
        if (!error.body?.errors) throw error;
        throw new Error(error.body.errors.join(' '));
      }
    },
  });
  if (!result) return;

  if (newer) {
    showPlan(newer, file);
    await reload();
    notice('The groups have changed since this preview. Look at the new plan before you apply it.', 'warn');
    (planPlace.querySelector('[data-action="apply"]') ?? planPlace.querySelector('[data-action="discard"]')).focus();
    return;
  }
  discardPlan();
  const hasAnswered = await reload();
  if (result.lost) {
    notice(...unconfirmed(hasAnswered, 'Check the groups before you upload the file again.'));
    return;
  }
  const { created, updated, warnings } = result.answer;
  const text = [`Applied: ${created.length} created, ${updated.length} updated.`, ...warnings].join(' ');
  notice(text, warnings.length ? 'warn' : 'ok');
}


/* Events ================================================================== */

const ACTIONS = {
  new: () => newGroup(),
  upload: () => upload(),
  apply: () => applyPlan(),
  discard: () => discardPlan(),
  retry: () => reload(),
  edit: () => editGroup(shown.group),
  delete: () => deleteGroup(shown.group),
  remove: (button) => removeMember(Number(button.dataset.user)),
};

document.getElementById('page').addEventListener('click', (event) => {
  const chosen = event.target.closest('[data-group]');
  if (chosen) {
    window.location.hash = `group=${chosen.dataset.group}`;
    return;
  }
  const button = event.target.closest('[data-action]');
  if (button) ACTIONS[button.dataset.action](button);
});

addForm.addEventListener('submit', addMember);

window.addEventListener('hashchange', () => {
  choose();
  /* On a small screen only one of the two is visible, so the focus follows. */
  if (!listPlace.checkVisibility()) titlePlace.focus();
  else if (!document.activeElement.checkVisibility()) listPlace.querySelector('[aria-current]')?.focus();
});

reload();
