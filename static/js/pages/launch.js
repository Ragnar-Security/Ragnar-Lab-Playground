/* Page /launch: choose a lab and launch it. The markup comes from
 * views/launch.js.
 *
 * The chosen lab is in the address (/launch#lab=<name>). So on a phone, where
 * the details cover the list, the Back button leads back to the list.
 *
 * The portal answers a launch at once with a job, and My labs shows its steps.
 * If the answer gets lost, this page looks for the job. It never sends a launch
 * a second time by itself. */

import { get } from '../core/api.js';
import { patch } from '../core/patch.js';
import { labDetail, labList } from '../views/launch.js';
import { loadError } from '../views/load_error.js';
import { sendLaunch } from './launching.js';
import { fillRdpHelp } from './rdp_help.js';

const place = document.getElementById('launch');
const list = document.getElementById('lab-list');
const detail = document.getElementById('lab-detail');
const filter = document.getElementById('lab-filter');
const isStaff = 'staff' in place.dataset;

/* After a lost answer: how long to look for the job, and how often */
const CHECK_MS = 30_000;
const CHECK_EVERY_MS = 2000;

/* A choice made for one lab must not decide where the next one runs. */
const NOTHING_CHOSEN = { choice: null, groupSlug: '', message: null };

const state = {
  labs: null, lab: null, isStaff, hasNetworks: true, groups: null, groupsError: null, isSending: false,
  ...NOTHING_CHOSEN,
};


/* Showing ================================================================= */

function nameInAddress() {
  return new URLSearchParams(window.location.hash.slice(1)).get('lab');
}

function draw() {
  patch(list, labList({ labs: state.labs, filter: filter.value, chosen: state.lab?.display_name }));
  patch(detail, labDetail(state));
  detail.hidden = state.lab === null;
}

/* Takes the lab from the address. Without one, the details are not in sight on a
 * small screen; a wide one has room for them and shows the last or the first. */
function choose() {
  const { labs } = state;
  const inAddress = labs.find((lab) => lab.display_name === nameInAddress());
  const lab = inAddress ?? state.lab ?? labs[0] ?? null;
  if (lab !== state.lab) Object.assign(state, NOTHING_CHOSEN, { lab });
  place.classList.toggle('is-open', inAddress !== undefined);
  draw();
  if (isStaff && lab?.group_mode) loadStaffFacts();
}

/* On a small screen, the button that had the focus is not in sight any more. */
function moveFocus() {
  if (list.checkVisibility() && detail.checkVisibility()) return;
  const isOpen = place.classList.contains('is-open');
  const target = isOpen ? detail.querySelector('h2') : list.querySelector('[aria-current]');
  if (isOpen) window.scrollTo(0, 0);
  target?.focus({ preventScroll: isOpen });
}

async function load() {
  try {
    state.labs = (await get('/templates')).deployment_groups;
  } catch (error) {
    patch(list, loadError(error.message));
    return;
  }
  state.lab = null;
  choose();
}


/* Who a lab is for (staff) ================================================ */

let isLoadingFacts = false;

/* What the choice needs: the groups, and whether "just me" is possible. */
async function loadStaffFacts() {
  if (state.groups || isLoadingFacts) return;
  isLoadingFacts = true;
  state.groupsError = null;
  draw();
  const [groups, account] = await Promise.allSettled([get('/admin/groups'), get('/auth/me')]);
  isLoadingFacts = false;
  if (groups.status === 'fulfilled') state.groups = groups.value.groups;
  else state.groupsError = `The groups could not be loaded. ${groups.reason.message}`;
  /* If this is not known, the portal still refuses what is not possible. */
  const user = account.value?.user;
  if (user) state.hasNetworks = user.entry_vlan_tag !== null && user.internal_vlan_tag !== null;
  draw();
}


/* Launching =============================================================== */

function say(text, kind = 'bad', hasJob = false) {
  state.message = { text, kind, hasJob };
  draw();
}

/* The fields of the form, or null after saying what is missing */
function launchFields() {
  const { lab, choice, groupSlug } = state;
  const fields = { deployment_group: lab.display_name };
  if (!isStaff || !lab.group_mode) return fields;
  if (!choice) {
    say('Choose who this lab is for: a student group, or just you.');
    return null;
  }
  if (choice === 'group' && !groupSlug) {
    say('Choose the student group this lab is for.');
    return null;
  }
  return { ...fields, deploy_for: choice, ...(choice === 'group' && { group_slug: groupSlug }) };
}

function openJob(job) {
  window.location.assign(`/labs#job=${encodeURIComponent(job.id)}`);
}

/* Looks for a launch of this lab that was not there before. Returns its job;
 * null if the portal shows none; undefined if it does not answer either. */
async function findJob(name, knownIds) {
  const end = Date.now() + CHECK_MS;
  let found;
  while (Date.now() < end) {
    try {
      const { jobs } = await get('/api/jobs', { timeout: 10_000 });
      found = jobs.find((job) => job.kind === 'launch' && job.lab === name && !knownIds.has(job.id)) ?? null;
      if (found) return found;
    } catch {
      found = undefined;
    }
    await new Promise((resolve) => { setTimeout(resolve, CHECK_EVERY_MS); });
  }
  return found;
}

/* Sends the launch. Returns the job to show, or null after saying why not. */
async function startJob(fields) {
  let knownIds;
  try {
    knownIds = new Set((await get('/api/jobs')).jobs.map((job) => job.id));
  } catch (error) {
    say(`${error.message} Nothing was launched.`);
    return null;
  }
  try {
    return (await sendLaunch(fields))?.job ?? null;
  } catch (error) {
    if (!error.lost) {
      say(error.message, 'bad', Boolean(error.body?.job));
      return null;
    }
  }
  say('No answer from the portal. Checking whether it worked.', 'warn');
  const job = await findJob(fields.deployment_group, knownIds);
  if (!job) {
    say(job === null ? 'The portal shows no launch. You can try again.'
      : 'The portal still does not answer. Look at My labs before you try again.', 'warn');
  }
  return job;
}

async function launch() {
  if (state.isSending) return;
  state.message = null;
  const fields = launchFields();
  if (!fields) return;
  state.isSending = true;
  draw();
  const job = await startJob(fields);
  if (job) {
    /* The button stays off until the next page is there. */
    openJob(job);
    return;
  }
  state.isSending = false;
  draw();
}


/* Events ================================================================== */

/* Whether the details were opened from the list, so that Back closes them */
let cameFromList = false;

function openLab(name) {
  cameFromList = true;
  window.location.hash = new URLSearchParams({ lab: name });
}

function closeLab() {
  if (cameFromList) {
    window.history.back();
  } else {
    window.location.hash = '';
  }
}

place.addEventListener('click', (event) => {
  const button = event.target.closest('button');
  if (!button) return;
  const { lab, action, dialog, user } = button.dataset;
  if (lab !== undefined) openLab(lab);
  else if (dialog === 'rdp-help') fillRdpHelp({ user: user || null });
  else if (action === 'all-labs') closeLab();
  else if (action === 'launch') launch();
  else if (action === 'load-groups') loadStaffFacts();
  else if (action === 'retry') load();
});

detail.addEventListener('change', ({ target }) => {
  if (target.name === 'deploy_for') state.choice = target.value;
  else if (target.name === 'group_slug') state.groupSlug = target.value;
  state.message = null;
  draw();
});

filter.addEventListener('input', () => { if (state.labs) draw(); });

window.addEventListener('hashchange', () => {
  if (!state.labs) return;
  choose();
  moveFocus();
});

/* The Back button can bring this page back as it was left. */
window.addEventListener('pageshow', (event) => {
  if (!event.persisted) return;
  state.isSending = false;
  if (state.labs) draw();
});

load();
