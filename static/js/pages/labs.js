/* Page /labs: shows what the portal is doing and which labs run, and sends
 * extend, destroy, try again and hide. The markup comes from views/labs.js.
 *
 * The portal is the only one that knows. The page asks it again and again, more
 * often while something runs, and not at all while the tab is hidden. So a
 * reload, a second device and a lost connection need no code of their own.
 *
 * - There is one request of each kind at a time. A new one cancels the old one,
 *   and everything is asked again after a change, so an old answer never
 *   replaces a newer one.
 * - If the answer to a change gets lost, the page says so and looks for a sign
 *   that it was made. It never sends a change a second time by itself. */

import { get, isCancelled, post } from '../core/api.js';
import { confirmDialog } from '../core/dialog.js';
import { showLabSummary } from '../core/lab_summary.js';
import { patch } from '../core/patch.js';
import { announce, copyText, notice } from '../core/ui.js';
import { doneSentence, jobReport } from '../views/jobs.js';
import { labsPage } from '../views/labs.js';
import { rdpAccess } from '../views/rdp.js';
import { formData, sendLaunch } from './launching.js';
import { fillRdpHelp } from './rdp_help.js';

const place = document.getElementById('labs');

/* Milliseconds between two questions */
const WHILE_RUNNING = 2000;
const WHILE_RUNNING_LONG = 4000;  // after the first minute
const WHILE_WAITING = 10_000;     // for an address, or for the portal to answer
const OTHERWISE = 30_000;

/* How long the page looks for a sign of a change whose answer got lost */
const CHECK_MS = 30_000;


/* State =================================================================== */

let jobs = null;  // the last answer of GET /api/jobs
let labs = null;  // the last answer of GET /api/labs

/* What went wrong with the last question, by its name; null if nothing did */
const problems = { jobs: null, labs: null };

/* The state in which this page has last seen each job */
const lastStates = new Map();

/* Jobs that are done, until the labs are loaded again */
const ending = new Set();

/* What the page waits for, by the id of a job or the key of a launch */
const busy = new Map();

/* Changes whose answer got lost, see watchFor() */
const checks = new Set();

function draw() {
  patch(place, labsPage({
    jobs, labs, ending: [...ending], busy: Object.fromEntries(busy), problem: problems.jobs ?? problems.labs,
  }));
}


/* Running times =========================================================== */

/* The portal sends whole seconds, so each answer is a little off in another
 * way, and a clock that follows them all would stutter. This keeps the moment a
 * time started or ends, as long as the answers agree with it. */
const moments = new Map();

function steadyMoment(key, moment) {
  const before = moments.get(key);
  const isSame = before !== undefined && Math.abs(before - moment) < 2;
  if (!isSame) moments.set(key, moment);
  return isSame ? before : moment;
}

function withSteadyTime(job) {
  if (job.state !== 'running') return job;
  const now = Date.now() / 1000;
  return { ...job, seconds: now - steadyMoment(`job ${job.id}`, now - job.seconds) };
}

function withSteadyEnd(lab) {
  if (!(lab.seconds_left > 0)) return lab;
  const now = Date.now() / 1000;
  const left = steadyMoment(`lab ${lab.launch}`, now + lab.seconds_left) - now;
  return left > 0 ? { ...lab, seconds_left: left } : lab;
}


/* Asking ================================================================== */

/* Asks for `path` now and then again and again: `take` gets each answer, and
 * `pause` says how long to wait after it. ask() starts over at once. */
function repeat(name, path, { timeout, take, pause }) {
  let current = null;
  let timer;

  function stop() {
    clearTimeout(timer);
    current?.abort();
    current = null;
  }

  async function ask() {
    stop();
    const mine = new AbortController();
    current = mine;
    let answer = null;
    try {
      answer = await get(path, { signal: mine.signal, timeout });
      problems[name] = null;
    } catch (error) {
      if (isCancelled(error)) return;
      problems[name] = error.lost
        ? 'The portal does not answer. What you see may be old; this page keeps asking.' : error.message;
    }
    if (answer) take(answer);
    draw();
    if (current === mine && !document.hidden) timer = setTimeout(ask, pause());
  }

  return { ask, stop };
}

function takeJobs(newJobs) {
  jobs = newJobs;
  for (const job of jobs) {
    const before = lastStates.get(job.id);
    lastStates.set(job.id, job.state);
    if (before === undefined || before === job.state) continue;
    /* It has ended, or it is clear now how it has ended. */
    if (job.state === 'done') {
      ending.add(job.id);
      notice(doneSentence(job));
    } else if (job.message) {
      announce(job.message);
    }
    askForLabs.ask();
  }
  settleChecks('jobs');
}

function takeLabs(newLabs) {
  labs = newLabs;
  ending.clear();
  showLabSummary(labs);
  settleChecks('labs');
}

const askForJobs = repeat('jobs', '/api/jobs', {
  timeout: 10_000,
  take: (answer) => takeJobs(answer.jobs.map(withSteadyTime)),
  pause() {
    if (checks.size) return WHILE_RUNNING;
    const running = (jobs ?? []).filter((job) => job.state === 'running');
    if (running.some((job) => job.seconds < 60)) return WHILE_RUNNING;
    if (running.length) return WHILE_RUNNING_LONG;
    return problems.jobs ? WHILE_WAITING : OTHERWISE;
  },
});

const askForLabs = repeat('labs', '/api/labs', {
  take: (answer) => takeLabs(answer.labs.map(withSteadyEnd)),
  pause() {
    if (checks.size) return WHILE_RUNNING;
    const isWaiting = problems.labs
      || labs.some((lab) => lab.hosts.some((host) => host.state === 'no_address'));
    return isWaiting ? WHILE_WAITING : OTHERWISE;
  },
});

function askForAll() {
  askForJobs.ask();
  askForLabs.ask();
}


/* Lost answers ============================================================ */

/* A change is `{ kind, key, name, jobsBefore, secondsBefore }`: 'launch',
 * 'destroy' or 'extend', the key it has in `busy`, the name of the lab, and
 * what the page knew before it was sent. Each of these returns the sentence
 * that settles it, '' if the page shows by itself what happened, or null if
 * there is no sign yet. */
const signs = {
  /* A job that is new, or that runs now */
  job({ kind, key, name, jobsBefore }) {
    const job = jobs?.find((one) => one.kind === kind
      && (kind === 'launch' ? one.lab === name : one.launch === key)
      && (one.state === 'running' || !jobsBefore.has(one.id)));
    if (!job) return null;
    return job.state === 'done' ? doneSentence(job) : '';
  },
  /* The lab is not there any more, or has more time than before */
  lab({ kind, key, name, secondsBefore }) {
    const lab = labs?.find((one) => one.launch === key);
    if (!lab) return `${name} is not in the list any more.`;
    return kind === 'extend' && lab.seconds_left > secondsBefore + 5 ? `${name} has more time.` : null;
  },
};

const NO_SIGN = {
  launch: () => 'The portal shows no launch. You can try again.',
  destroy: (name) => `The portal still lists ${name} and does not show that it is being destroyed. You can try again.`,
  extend: (name) => `The portal shows no extra time for ${name}. You can try again.`,
};

function endCheck(check, text, kind) {
  clearTimeout(check.timer);
  checks.delete(check);
  busy.delete(check.key);
  notice(text, kind);
}

/* After an answer: has it settled something? `source` is what was loaded. */
function settleChecks(source) {
  for (const check of checks) {
    const looks = {
      launch: { jobs: signs.job }, destroy: { jobs: signs.job, labs: signs.lab }, extend: { labs: signs.lab },
    }[check.kind];
    if (!looks[source]) continue;
    check.hasAnswer = true;
    const text = looks[source](check);
    if (text !== null) endCheck(check, text, 'ok');
    /* The list may be from before that. */
    if (text !== null && source === 'jobs') askForLabs.ask();
  }
}

/* The answer to this change got lost: look for a sign of it for a while. */
function watchFor(change) {
  const check = { ...change, hasAnswer: false };
  checks.add(check);
  check.timer = setTimeout(() => {
    const isSure = check.hasAnswer && !problems.jobs && !problems.labs;
    endCheck(check, isSure ? NO_SIGN[check.kind](check.name)
      : 'The portal still does not answer, so nobody knows whether it worked.', 'warn');
    draw();
  }, CHECK_MS);
  tell('No answer from the portal. Checking whether it worked.', 'warn');
  askForAll();
}


/* Changes ================================================================= */

/* A message about what the person has just done. They may be further down. */
function tell(text, kind) {
  notice(text, kind);
  document.getElementById('notice').scrollIntoView({ block: 'nearest' });
}

/* Sends a change and returns the answer. Returns null if it was refused, which
 * this tells, if the answer got lost, or if the person has thought better. */
async function send(change, request) {
  if (busy.has(change.key)) return null;
  const sent = { ...change, jobsBefore: new Set((jobs ?? []).map((job) => job.id)) };
  busy.set(change.key, change.kind);
  notice('');
  draw();
  try {
    const answer = await request();
    busy.delete(change.key);
    draw();
    return answer;
  } catch (error) {
    if (error.lost) {
      watchFor(sent);
    } else {
      busy.delete(change.key);
      tell(error.message, 'bad');
      askForAll();
    }
    draw();
    return null;
  }
}

/* The portal has begun: show the job at once, and then follow it. It may have
 * ended already. */
function follow(job) {
  lastStates.set(job.id, 'running');
  takeJobs([withSteadyTime(job), ...(jobs ?? []).filter((one) => one.id !== job.id)]);
  draw();
  askForJobs.ask();
  const heading = document.getElementById(`job-${job.id}`);
  heading?.focus({ preventScroll: true });
  heading?.closest('section').scrollIntoView({ block: 'nearest' });
}

async function destroy(lab) {
  const machines = lab.hosts.length === 1 ? 'Its machine' : `Its ${lab.hosts.length} machines`;
  const isWanted = await confirmDialog({
    title: `Destroy ${lab.name}?`,
    text: `${machines} and everything on them will be deleted${
      lab.group ? `, for everyone in ${lab.group}` : ''}. This cannot be undone.`,
    action: 'Destroy',
    danger: true,
  });
  if (!isWanted) return;
  const answer = await send({ kind: 'destroy', key: lab.launch, name: lab.name },
    () => post('/destroy', formData({ launch: lab.launch })));
  if (answer) follow(answer.job);
}

async function extend(lab) {
  const answer = await send(
    { kind: 'extend', key: lab.launch, name: lab.name, secondsBefore: lab.seconds_left },
    () => post('/extend', formData({ launch: lab.launch })));
  if (!answer) return;
  tell(`${lab.name} has more time.`, 'ok');
  askForLabs.ask();
}

async function retry(job) {
  const answer = await send({ kind: 'launch', key: job.id, name: job.lab }, () => sendLaunch(job.retry));
  if (answer) follow(answer.job);
}

/* Hiding changes nothing but the list, so a lost answer needs no check: the
 * next list shows whether it is still there. */
async function dismiss(job) {
  try {
    await post(`/api/jobs/${encodeURIComponent(job.id)}/dismiss`);
  } catch (error) {
    if (error.lost) tell('No answer from the portal. If it is still here, hide it again.', 'warn');
    else if (error.status !== 404) tell(error.message, 'bad');
  }
  askForJobs.ask();
}


/* Desktops ================================================================ */

function download(name, content) {
  const url = URL.createObjectURL(new Blob([content], { type: 'application/x-rdp' }));
  const link = document.createElement('a');
  link.href = url;
  link.download = name;
  link.click();
  /* Not at once: the browser may not have read it yet. */
  setTimeout(() => URL.revokeObjectURL(url), 60_000);
}


/* Events ================================================================== */

const jobActions = {
  retry,
  dismiss,
  'copy-report': (job, button) => copyText(jobReport(job), button),
};
const labActions = { extend, destroy };

place.addEventListener('click', (event) => {
  const button = event.target.closest('button');
  if (!button) return;
  const { action, job: jobId, launch, host: hostName, dialog } = button.dataset;
  const job = jobs?.find((one) => one.id === jobId);
  const lab = labs?.find((one) => one.launch === launch);
  const host = lab?.hosts.find((one) => one.name === hostName);
  if (job) jobActions[action]?.(job, button);
  else if (host && dialog === 'rdp-help') fillRdpHelp(rdpAccess(host));
  else if (host && action === 'rdp-file') download('lab.rdp', rdpAccess(host).file);
  else if (lab) labActions[action]?.(lab);
});

document.getElementById('reload').addEventListener('click', askForAll);

document.addEventListener('visibilitychange', () => {
  if (document.hidden) {
    askForJobs.stop();
    askForLabs.stop();
  } else {
    askForAll();
  }
});

/* The launch page names the job it has started. It may be done already. Then
 * this page says so once, and not again after a reload. */
const startedJob = new URLSearchParams(window.location.hash.slice(1)).get('job');
if (startedJob) {
  lastStates.set(startedJob, 'running');
  window.history.replaceState(null, '', window.location.pathname + window.location.search);
}

draw();
askForAll();
