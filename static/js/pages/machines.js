/* Page /machines: every machine for staff, with the launches and destroys that
 * are under way above them. The markup comes from views/machines.js.
 *
 * The list is the portal's records (GET /admin/vms); GET /api/labs adds
 * address, state and time left when it arrives. GET /api/jobs says what is
 * under way. The page asks for it every 2 seconds while something runs, every
 * 30 seconds otherwise, and not at all while its tab is hidden.
 *
 * The ticked machines are kept by the number of their record, never by their
 * place in the list, and a machine that leaves the list leaves the selection. */

import { get, post } from '../core/api.js';
import { confirmDialog, openDialog } from '../core/dialog.js';
import { html } from '../core/dom.js';
import { showLabSummary } from '../core/lab_summary.js';
import { patch } from '../core/patch.js';
import { announce, copyText, notice } from '../core/ui.js';
import { jobReport } from '../views/jobs.js';
import { loadError } from '../views/load_error.js';
import {
  clearQuestion, destroyQuestion, filterRows, headCounts, jobsView, machineRows, machineTable,
  namedMachine, noticesView, unsettledView,
} from '../views/machines.js';

const FAST_MS = 2000;
const SLOW_MS = 30_000;

const page = document.getElementById('page');
const counts = document.getElementById('machines-counts');
const jobsPlace = document.getElementById('machine-jobs');
const filter = document.getElementById('machines-filter');
const problemsPlace = document.getElementById('machines-problem');
const selectionBar = document.getElementById('selection');
const selectAll = document.getElementById('select-all');
const tablePlace = document.getElementById('machines');

let isRemoved = false;    // which of the two lists is shown
let records = null;       // null until the first answer
let labs = null;
let jobs = [];
let unsettled = [];
let rows = [];            // what the table shows
const selected = new Set();   // record ids
const busy = new Set();       // ids of jobs that the page is sending something for
const problems = { records: '', labs: '', jobs: '' };


/* Showing ================================================================= */

/* Above the list: what could not be loaded, and what the portal says about the
 * labs of the machines that are shown. */
function showProblems() {
  patch(problemsPlace, html`${Object.entries(problems)
    .filter(([, text]) => text)
    .map(([name, text]) => html`<p class="prose warn" data-key="${name}">${text}</p>`)}${
    noticesView(isRemoved ? [] : rows)}`);
}

const canBeTicked = (row) => !isRemoved && !row.isGame;

function showSelection() {
  const possible = rows.filter(canBeTicked).length;
  selectionBar.hidden = possible === 0;
  selectAll.checked = possible > 0 && selected.size === possible;
  selectAll.indeterminate = selected.size > 0 && selected.size < possible;
  document.getElementById('selected-count').textContent = selected.size ? `${selected.size} selected` : '';
  document.getElementById('selected-actions').hidden = selected.size === 0;
}

function showMachines() {
  if (records === null) return;
  const all = machineRows(records, isRemoved ? null : labs);
  rows = filterRows(all, filter.value);
  const listed = new Set(rows.filter(canBeTicked).map((row) => row.id));
  for (const id of selected) {
    if (!listed.has(id)) selected.delete(id);
  }
  patch(tablePlace, machineTable(rows, { selected: [...selected], isRemoved, total: all.length }));
  /* patch() leaves what a person has ticked; the selection is the truth. */
  for (const box of tablePlace.querySelectorAll('[data-select]')) {
    box.checked = selected.has(Number(box.dataset.select));
  }
  counts.textContent = headCounts(all, isRemoved);
  showProblems();
  showSelection();
}

function showJobs() {
  patch(jobsPlace, html`${jobsView(jobs, busy)}${unsettledView(unsettled)}`);
}


/* Loading ================================================================= */

/* An answer that is older than one asked for later is thrown away. */
const asked = { records: 0, labs: 0, jobs: 0 };

/* Asks for one of the three lists. apply() gets the newest answer only; a
 * failure leaves what is on the page and says so above it. */
async function ask(name, path, apply, trouble) {
  asked[name] += 1;
  const ticket = asked[name];
  let answer;
  try {
    answer = await get(path);
  } catch (error) {
    if (ticket !== asked[name]) return;
    problems[name] = `${trouble} ${error.message}`;
    if (name === 'records' && records === null) patch(tablePlace, loadError(error.message));
    showProblems();
    return;
  }
  if (ticket !== asked[name]) return;
  problems[name] = '';
  showProblems();
  apply(answer);
}

function loadRecords() {
  return ask('records', `/admin/vms?status=${isRemoved ? 'destroyed' : 'active'}`, (answer) => {
    records = answer.vms;
    showMachines();
  }, 'The list of machines could not be loaded.');
}

function loadLabs() {
  if (isRemoved) return Promise.resolve();
  return ask('labs', '/api/labs?scope=all', (answer) => {
    labs = answer.labs;
    showMachines();
  }, 'Addresses, states and times could not be loaded.');
}

let loadedAt = 0;

function loadMachines() {
  loadedAt = Date.now();
  return Promise.all([loadRecords(), loadLabs()]);
}

function loadJobs() {
  return ask('jobs', '/api/jobs?scope=all', (answer) => {
    const running = new Set(answer.jobs.filter((job) => job.state === 'running').map((job) => job.id));
    const hasEnded = jobs.some((job) => job.state === 'running' && !running.has(job.id));
    jobs = answer.jobs;
    unsettled = answer.unsettled;
    showJobs();
    /* What a job has done shows in the list. */
    if (hasEnded) loadMachines();
  }, 'What is under way could not be loaded.');
}

let timer = null;

function schedule() {
  clearTimeout(timer);
  if (document.hidden) return;
  const delay = jobs.some((job) => job.state === 'running') ? FAST_MS : SLOW_MS;
  timer = setTimeout(async () => {
    await loadJobs();
    if (Date.now() - loadedAt >= SLOW_MS) await loadMachines();
    schedule();
  }, delay);
}

/* After a change, or when the tab comes back: everything, at once. */
async function refresh() {
  clearTimeout(timer);
  await Promise.all([loadJobs(), loadMachines()]);
  schedule();
}

/* The status bar counts the person's own labs, which a change here may touch. */
async function updateStatusBar() {
  try {
    showLabSummary((await get('/api/labs?scope=mine')).labs);
  } catch {
    /* The bar stays as it was when the page opened; the next page corrects it. */
  }
}

async function afterChange() {
  await refresh();
  updateStatusBar();
  /* The button that was pressed may be gone with its machine. */
  if (!document.activeElement || document.activeElement === document.body) filter.focus();
}


/* Destroy and extend ====================================================== */

async function activeRecords() {
  return new Map((await get('/admin/vms?status=active')).vms.map((record) => [record.id, record]));
}

/* A job that the portal has just answered with is shown at once, and stays
 * until a list of jobs arrives that was asked for after it. */
function showAccepted(job) {
  if (!job) return;
  asked.jobs += 1;
  jobs = [job, ...jobs.filter((one) => one.id !== job.id)];
  showJobs();
}

/* `chosen` are the rows as they were when the button was pressed: the question
 * names them, and exactly their ids are sent, whatever the list does meanwhile. */
async function destroy(chosen) {
  const ids = chosen.map((row) => row.id);
  const result = await openDialog({
    ...destroyQuestion(chosen),
    action: 'Destroy',
    danger: true,
    send: async () => {
      try {
        const answer = await post('/admin/bulk-destroy', { vm_ids: ids });
        showAccepted(answer.job);
        return answer;
      } catch (error) {
        showAccepted(error.body?.job);
        throw error;
      }
    },
    check: async () => {
      const active = await activeRecords();
      return ids.every((id) => !active.has(id)) || null;
    },
  });
  if (!result) return;

  for (const id of ids) selected.delete(id);
  notice(result.lost ? 'The portal did not answer. Look at the machines before you try again.' : '', 'warn');
  await afterChange();
}

async function extend(chosen) {
  const ids = chosen.map((row) => row.id);
  const machines = `${ids.length} ${ids.length === 1 ? 'machine' : 'machines'}`;
  const result = await openDialog({
    title: `Extend ${machines} by 24 hours?`,
    body: html`<ul>${chosen.map((row) => html`<li>${namedMachine(row)}</li>`)}</ul>`,
    action: 'Extend',
    /* No check() after a lost answer: a later end may be somebody else's doing,
     * and extending twice adds two days. The person looks at the list. */
    send: () => post('/admin/bulk-extend', { vm_ids: ids }),
  });
  if (!result) return;

  if (result.lost) {
    notice('The portal did not confirm your request. The list shows when each machine ends now; '
      + 'look before you extend again.', 'warn');
  } else {
    const done = result.answer?.extended ?? ids.length;
    if (done < ids.length) notice(`Extended ${done} of ${machines} by 24 hours. The others cannot be extended.`, 'warn');
    else notice(`Extended ${machines} by 24 hours.`);
  }
  await afterChange();
}


/* Launches and jobs ======================================================= */

async function clear(launch) {
  let isSent = false;
  let wasSettled = false;
  const result = await openDialog({
    title: 'Clear this launch?',
    body: html`<p class="prose">${clearQuestion(launch)}</p>`,
    action: 'Clear',
    danger: true,
    send: async () => {
      isSent = true;
      try {
        await post(`/admin/unsettled/${encodeURIComponent(launch.deployment)}/clear`);
      } catch (error) {
        /* Not listed any more: somebody else was first. */
        if (error.status !== 404) throw error;
        wasSettled = true;
      }
    },
    check: async () => {
      const now = (await get('/api/jobs?scope=all')).unsettled;
      return !now.some((one) => one.deployment === launch.deployment) || null;
    },
  });
  if (!isSent) return;

  if (result?.lost) notice('The portal did not answer. Look whether the launch is still listed.', 'warn');
  else if (wasSettled) notice('This launch has been settled meanwhile. Nothing was cleared.', 'warn');
  else if (result) notice(`Cleared. ${launch.owner} can launch again.`);
  await refresh();
}

function launchForm(fields) {
  const data = new FormData();
  for (const [name, value] of Object.entries(fields)) data.append(name, value);
  return data;
}

async function sendAgain(job) {
  try {
    await post('/create', launchForm(job.retry));
    notice('');
  } catch (error) {
    const confirmation = error.body?.replacement_confirmation;
    if (!error.body?.replacement_available) {
      notice(error.message, error.lost ? 'warn' : 'bad');
      return;
    }
    const isWanted = await confirmDialog({
      title: 'Start a replacement?', text: error.message, action: 'Start the replacement',
    });
    if (!isWanted) return;
    try {
      await post('/create', launchForm({ ...job.retry, replacement_confirmation: confirmation }));
    } catch (again) {
      notice(again.message, again.lost ? 'warn' : 'bad');
    }
  }
}

async function dismiss(job) {
  try {
    await post(`/api/jobs/${encodeURIComponent(job.id)}/dismiss`);
  } catch (error) {
    notice(error.message, error.lost ? 'warn' : 'bad');
  }
}

/* Runs send(job) for a button of a job, one at a time per job. */
async function forJob(id, send) {
  const job = jobs.find((one) => one.id === id);
  if (!job || busy.has(id)) return;
  busy.add(id);
  showJobs();
  await send(job);
  busy.delete(id);
  showJobs();
  await refresh();
}


/* Events ================================================================== */

const rowOf = (id) => rows.find((row) => row.id === Number(id));

const ACTIONS = {
  destroy: (button) => destroy([rowOf(button.dataset.id)]),
  extend: (button) => extend([rowOf(button.dataset.id)]),
  'destroy-selected': () => destroy(rows.filter((row) => selected.has(row.id))),
  'extend-selected': () => {
    const chosen = rows.filter((row) => selected.has(row.id) && !row.isReplaced && !row.isLeftover);
    if (chosen.length) extend(chosen);
    else notice('These machines are to be removed and cannot be extended.', 'warn');
  },
  clear: (button) => clear(unsettled.find((one) => one.deployment === button.dataset.deployment)),
  retry: (button) => {
    /* Without a job, this is the "try again" of a list that did not load. */
    if (button.dataset.job) forJob(button.dataset.job, sendAgain);
    else refresh();
  },
  dismiss: (button) => forJob(button.dataset.job, dismiss),
  'copy-report': (button) => copyText(jobReport(jobs.find((one) => one.id === button.dataset.job)), button),
};

page.addEventListener('click', (event) => {
  const button = event.target.closest('[data-action]');
  if (button) ACTIONS[button.dataset.action](button);
});

page.addEventListener('change', (event) => {
  const { target } = event;
  if (target.name === 'show') {
    isRemoved = target.value === 'removed';
    records = null;
    selected.clear();
    counts.textContent = '';
    selectionBar.hidden = true;
    patch(tablePlace, html`<p class="panel__body weak" data-key="loading">Loading.</p>`);
    loadMachines();
    return;
  }
  if (target === selectAll) {
    for (const row of rows.filter(canBeTicked)) {
      if (target.checked) selected.add(row.id);
      else selected.delete(row.id);
    }
  } else if (target.dataset.select) {
    if (target.checked) selected.add(Number(target.dataset.select));
    else selected.delete(Number(target.dataset.select));
  } else {
    return;
  }
  showMachines();
  announce(`${selected.size} selected`);
});

filter.addEventListener('input', showMachines);

document.addEventListener('visibilitychange', () => {
  if (document.hidden) clearTimeout(timer);
  else refresh();
});

refresh();
