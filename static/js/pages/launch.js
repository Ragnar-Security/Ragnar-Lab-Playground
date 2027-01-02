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
import { changeUnderCheck, kindOf } from '../core/connection.js';
import { patch } from '../core/patch.js';
import { desktopOf, labDetail, labList } from '../views/launch.js';
import { loadError } from '../views/load_error.js';
import { addressOfJob, newRequestKey, sendLaunch } from './launching.js';
import { repeat } from './polling.js';
import { fillRdpHelp } from './rdp_help.js';

const place = document.getElementById('launch');
const list = document.getElementById('lab-list');
const detail = document.getElementById('lab-detail');
const filter = document.getElementById('lab-filter');
const isStaff = 'staff' in place.dataset;

/* After a lost answer: how long to look for the job at least, and how often */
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
  const position = state.labs.indexOf(state.lab);
  patch(list, labList({ labs: state.labs, filter: filter.value, chosen: position }));
  patch(detail, labDetail({ ...state, position }));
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
  if (isStaff && lab?.group_mode) loadAccount();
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
    patch(list, loadError(error.message, kindOf(error)));
    return;
  }
  state.lab = null;
  choose();
}


/* Who a lab is for (staff) ================================================ */

let isAccountLoaded = false;

/* Whether "just me" is possible. If that is not known, the portal still refuses
 * what is not. */
async function loadAccount() {
  if (isAccountLoaded) return;
  try {
    const { user } = await get('/auth/me');
    isAccountLoaded = true;
    state.hasNetworks = user.entry_vlan_tag !== null && user.internal_vlan_tag !== null;
  } catch {
    return;
  }
  draw();
}

let groupsRequest = 0;

/* The student groups, each time that somebody is about to choose one: another
 * administrator may have changed them since. */
async function loadGroups() {
  groupsRequest += 1;
  const request = groupsRequest;
  Object.assign(state, { groups: null, groupsError: null, groupSlug: '' });
  draw();
  let result;
  try {
    result = { groups: (await get('/admin/groups')).groups };
  } catch (error) {
    result = { groupsError: { text: `The groups could not be loaded. ${error.message}`, kind: kindOf(error) } };
  }
  if (request !== groupsRequest) return;
  Object.assign(state, result);
  draw();
}


/* Launching =============================================================== */

function say(text, kind, link = null) {
  const { message } = state;
  if (message?.text === text && message.kind === kind) return;
  state.message = { text, kind, link };
  draw();
}

/* The fields of the form, or null after saying what is missing */
function launchFields() {
  const { lab, choice, groupSlug } = state;
  const fields = { deployment_group: lab.display_name, request_key: newRequestKey() };
  if (!isStaff || !lab.group_mode) return fields;
  if (!choice) {
    say('Choose who this lab is for: a student group, or just you.', 'warn');
    return null;
  }
  if (choice === 'group' && !groupSlug) {
    say('Choose the student group this lab is for.', 'warn');
    return null;
  }
  return { ...fields, deploy_for: choice, ...(choice === 'group' && { group_slug: groupSlug }) };
}

/* Looks for the job of a launch whose answer got lost. While the portal does not
 * answer, it goes on looking. Returns null if the portal answers and still
 * shows no such job after a while. */
function findJob(fields) {
  const began = Date.now();
  const tell = () => say(changeUnderCheck(`${fields.deployment_group} may have started.`), 'connection', '/labs');
  return new Promise((resolve) => {
    const search = repeat('/api/jobs', {
      timeout: 10_000,
      pause: () => CHECK_EVERY_MS,
      fail: tell,
      take({ jobs }) {
        const job = jobs.find((one) => one.request_key === fields.request_key) ?? null;
        if (!job && Date.now() - began < CHECK_MS) return;
        search.stop();
        resolve(job);
      },
    });
    tell();
    search.ask();
  });
}

/* Whether the last launch was not sent, because this device was offline */
let isUnsent = false;

/* Sends the launch. Returns the job to show, or null after saying why not. */
async function startJob(fields) {
  try {
    return (await sendLaunch(fields))?.job ?? null;
  } catch (error) {
    if (!error.lost) {
      isUnsent = error.unsent === true;
      say(error.message, kindOf(error), error.body?.job && addressOfJob(error.body.job));
      return null;
    }
  }
  const job = await findJob(fields);
  if (!job) {
    say('The portal answers, but it shows no launch from here. Look at My labs before you try again.',
      'warn', '/labs');
  }
  return job;
}

async function launch() {
  if (state.isSending) return;
  state.message = null;
  isUnsent = false;
  const fields = launchFields();
  if (!fields) return;
  state.isSending = true;
  draw();
  const job = await startJob(fields);
  if (job) {
    /* The button stays off until the next page is there. */
    window.location.assign(addressOfJob(job));
    return;
  }
  state.isSending = false;
  draw();
}


/* Events ================================================================== */

/* Whether the details were opened from the list, so that Back closes them */
let cameFromList = false;

function openLab(lab) {
  cameFromList = true;
  window.location.hash = new URLSearchParams({ lab: lab.display_name });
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
  const { lab: position, action, dialog } = button.dataset;
  if (position !== undefined) openLab(state.labs[position]);
  else if (dialog === 'rdp-help') fillRdpHelp({ user: desktopOf(state.lab).connect.username });
  else if (action === 'all-labs') closeLab();
  else if (action === 'launch') launch();
  else if (action === 'load-groups') loadGroups();
  else if (action === 'retry') load();
});

detail.addEventListener('change', ({ target }) => {
  if (target.name === 'deploy_for') state.choice = target.value;
  else if (target.name === 'group_slug') state.groupSlug = target.value;
  state.message = null;
  draw();
  if (target.name === 'deploy_for' && state.choice === 'group') loadGroups();
});

filter.addEventListener('input', () => { if (state.labs) draw(); });

window.addEventListener('hashchange', () => {
  if (!state.labs) return;
  choose();
  moveFocus();
});

window.addEventListener('online', () => {
  if (!state.labs) {
    load();
  } else if (isUnsent) {
    isUnsent = false;
    say('This device is online again. Nothing was launched, so try again.', 'ok');
  }
});

/* The Back button can bring this page back as it was left. */
window.addEventListener('pageshow', (event) => {
  if (!event.persisted) return;
  state.isSending = false;
  if (state.labs) draw();
});

load();
