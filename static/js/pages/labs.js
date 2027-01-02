/* Page /labs: shows what the portal is doing and which labs run, and sends
 * extend, destroy, try again and hide. The markup comes from views/labs.js.
 *
 * The portal is the only one that knows. The page asks it again and again (see
 * polling.js), so a reload, a second device and a lost connection need no code
 * of their own. Everything is asked again after a change, so an old answer never
 * replaces a newer one.
 *
 * If the answer to a change gets lost, the page says so and looks for a sign
 * that it was made. It never sends a change a second time by itself. What is on
 * the page stays while the portal does not answer, with the time it is from. */

import { changeUnderCheck, clockTime, kindOf, listUnderCheck } from '../core/connection.js';
import { confirmDialog } from '../core/dialog.js';
import { showLabSummary } from '../core/lab_summary.js';
import { focusTitle, patch } from '../core/patch.js';
import { announce, copyText, notice } from '../core/ui.js';
import { doneSentence, jobReport } from '../views/jobs.js';
import { labsPage } from '../views/labs.js';
import { rdpAccess } from '../views/rdp.js';
import { newRequestKey, sendChange, sendLaunch } from './launching.js';
import { repeat } from './polling.js';
import { closeRdpHelp, fillRdpHelp, isRdpHelpOpen } from './rdp_help.js';

const place = document.getElementById('labs');

/* Milliseconds between two questions */
const WHILE_RUNNING = 2000;
const WHILE_RUNNING_LONG = 4000;  // after the first minute
const WHILE_WAITING = 10_000;     // for a machine that is coming up
const OTHERWISE = 30_000;

/* After a lost answer: how long the page looks for a sign of it at least */
const CHECK_MS = 30_000;


/* State =================================================================== */

let jobs = null;  // the last answer of GET /api/jobs
let labs = null;  // the last answer of GET /api/labs

/* For each of the two: the error if the last question got no answer, and when
 * the last answer came */
const problems = { jobs: null, labs: null };
const seenAt = { jobs: null, labs: null };

/* The state in which this page has last seen each job */
const lastStates = new Map();

/* Jobs that are done, by their id, until the labs are loaded again */
const ending = new Map();

/* The job that the address names, until it has been put in sight */
let jobInAddress = null;

/* What the page waits for, by the id of a job or the key of a launch */
const busy = new Map();

/* Changes whose answer got lost, see watchFor() */
const checks = new Set();

function problemLine() {
  const name = problems.jobs ? 'jobs' : 'labs';
  const error = problems[name];
  if (!error) return null;
  return { kind: kindOf(error), text: error.lost ? listUnderCheck(seenAt[name]) : error.message };
}

/* The time of the last answer, if the question after it got none */
function lastSeen(name) {
  return problems[name]?.lost && seenAt[name] ? clockTime(seenAt[name]) : null;
}

function draw() {
  patch(place, labsPage({
    jobs,
    labs,
    ending: [...ending.keys()],
    busy: Object.fromEntries(busy),
    checking: [...checks].filter((check) => check.kind === 'destroy').map((check) => check.key),
    contact: place.dataset.contact,
    problem: problemLine(),
    jobsSeen: lastSeen('jobs'),
    labsSeen: lastSeen('labs'),
  }));
  checkHelp();
}

/* Puts a job in sight, and the focus on its heading. */
function reveal(jobId) {
  const heading = document.getElementById(`job-${jobId}`);
  heading?.focus({ preventScroll: true });
  heading?.closest('section').scrollIntoView({ block: 'nearest' });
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


/* Answers of the portal =================================================== */

/* Whether the page looks for this job, because the answer that should have
 * named it got lost */
function isAwaited(job) {
  return [...checks].some((check) => !check.jobsBefore.has(job.id) && isJobOf(check, job));
}

function takeJobs(newJobs) {
  let needsLabs = false;
  jobs = newJobs;
  for (const job of jobs) {
    const before = lastStates.get(job.id) ?? (isAwaited(job) ? 'running' : undefined);
    lastStates.set(job.id, job.state);
    if (before === undefined || before === job.state) continue;
    /* It has ended, or it is clear now how it has ended. What a job that is done
     * has left behind is only known from the labs, so its sentence waits. */
    if (job.state === 'done') ending.set(job.id, job);
    else if (job.message) announce(job.message);
    needsLabs = true;
  }
  if (settleChecks('jobs')) needsLabs = true;
  if (needsLabs) askForLabs.ask();
}

function takeLabs(newLabs) {
  labs = newLabs;
  for (const job of ending.values()) {
    notice(doneSentence(job, labs.some((lab) => lab.launch === job.launch)));
  }
  ending.clear();
  showLabSummary(labs);
  settleChecks('labs');
  labs = withLabsUnderCheck(newLabs);
}

/* The options of repeat() for one of the two lists */
function asking(name, { take, ...options }) {
  const show = () => {
    draw();
    tellCheck();
  };
  return {
    ...options,
    take(answer) {
      problems[name] = null;
      seenAt[name] = new Date();
      take(answer[name]);
      show();
      if (name === 'jobs' && jobInAddress) {
        reveal(jobInAddress);
        jobInAddress = null;
      }
    },
    fail(error) {
      problems[name] = error;
      show();
    },
  };
}

const askForJobs = repeat('/api/jobs', asking('jobs', {
  timeout: 10_000,
  take: (list) => takeJobs(list.map(withSteadyTime)),
  pause() {
    if (checks.size) return WHILE_RUNNING;
    const running = jobs.filter((job) => job.state === 'running');
    if (running.some((job) => job.seconds < 60)) return WHILE_RUNNING;
    return running.length ? WHILE_RUNNING_LONG : OTHERWISE;
  },
}));

/* Whether a machine of the lab will soon say more: it has no address yet, or its
 * state is not known. That does not count while its whole place is silent. */
function isComingUp(lab) {
  return !lab.notices.some((one) => one.kind === 'unreachable')
    && lab.hosts.some((host) => ['no_address', 'unknown'].includes(host.state));
}

const askForLabs = repeat('/api/labs', asking('labs', {
  take: (list) => takeLabs(list.map(withSteadyEnd)),
  pause() {
    if (checks.size) return WHILE_RUNNING;
    return labs.some(isComingUp) ? WHILE_WAITING : OTHERWISE;
  },
}));

function askForAll() {
  askForJobs.ask();
  askForLabs.ask();
}


/* Lost answers ============================================================ */

/* A change is `{ kind, key, name }`: 'launch', 'destroy' or 'extend', the key
 * it has in `busy`, and the name of the lab. A launch has its requestKey, an
 * extension secondsBefore, the time that was left, and a destroy the lab itself
 * with its position on the page. */

/* Whether a job is what this change has started. Somebody else may have launched
 * the same lab, so a launch is known by its request key only. */
function isJobOf(change, job) {
  if (job.kind !== change.kind) return false;
  return change.kind === 'launch' ? job.request_key === change.requestKey : job.launch === change.key;
}

const MAY_HAVE = {
  launch: (name) => `${name} may have started.`,
  destroy: (name) => `The portal may be destroying ${name}.`,
  extend: (name) => `${name} may have more time.`,
};

/* What the page says when it has found the job. One that is done gets its
 * sentence together with the labs. */
function foundJob(job) {
  if (job.state === 'done') return ['', 'ok'];
  if (job.state === 'failed') return [job.message, 'bad'];
  if (job.state === 'unconfirmed') return [job.message, 'warn'];
  return [job.kind === 'launch' ? `${job.lab} is starting.` : `${job.lab} is being destroyed.`, 'ok'];
}

/* For each kind of change: in which lists to look for a sign, and how. Returns
 * [sentence, kind of notice], or null as long as there is no sign. */
const jobSign = (change) => {
  const job = jobs.find((one) => isJobOf(change, one)
    && (one.state === 'running' || !change.jobsBefore.has(one.id)));
  return job ? foundJob(job) : null;
};

/* One list without the lab proves nothing: the server it runs on can leave a
 * machine out of an answer once. */
const MISSES_UNTIL_GONE = 3;

/* So a lab whose destroy got no answer stays on the page, where it was, until
 * the check is over. */
function withLabsUnderCheck(newLabs) {
  const shown = [...newLabs];
  for (const { kind, key, lab, position } of checks) {
    if (kind === 'destroy' && !shown.some((one) => one.launch === key)) shown.splice(position, 0, lab);
  }
  return shown;
}

const labSign = (change) => {
  const { kind, key, name, secondsBefore } = change;
  const lab = labs.find((one) => one.launch === key);
  change.misses = lab ? 0 : (change.misses ?? 0) + 1;
  if (!lab) {
    return change.misses >= MISSES_UNTIL_GONE ? [`${name} is not in the list any more.`, 'ok'] : null;
  }
  return kind === 'extend' && lab.seconds_left > secondsBefore + 5 ? [`${name} has more time.`, 'ok'] : null;
};

const SIGNS = {
  launch: { jobs: jobSign },
  destroy: { jobs: jobSign, labs: labSign },
  extend: { labs: labSign },
};

const NO_SIGN = {
  launch: () => 'The portal answers, but it shows no launch from here. You can try again.',
  destroy: (name) => `The portal answers, but it still lists ${name} and is not destroying it. You can try again.`,
  extend: (name) => `The portal answers, but ${name} has no more time than before. You can try again.`,
};

function endCheck(check, [text, kind]) {
  checks.delete(check);
  busy.delete(check.key);
  notice(text, kind);
}

/* After an answer about `source`: has it settled something? Without any sign for
 * a while, it is over too, but only once every list has been looked at. As long
 * as the portal does not answer, nothing is over. */
function settleChecks(source) {
  let hasFound = false;
  for (const check of checks) {
    const look = SIGNS[check.kind][source];
    if (!look) continue;
    const sign = look(check);
    if (sign) {
      endCheck(check, sign);
      hasFound = true;
    } else if (Date.now() - check.began >= CHECK_MS && !check.misses) {
      check.openLists.delete(source);
      if (!check.openLists.size) endCheck(check, [NO_SIGN[check.kind](check.name), 'warn']);
    }
  }
  return hasFound;
}

/* While a check is open, the notice says how things are: whether this device is
 * offline or the portal does not answer can change meanwhile. */
function tellCheck() {
  const check = [...checks].at(-1);
  if (!check) return;
  const text = changeUnderCheck(MAY_HAVE[check.kind](check.name));
  if (check.told === text) return;
  check.told = text;
  tell(text, 'connection');
}

/* The answer to this change got lost: look for a sign of it. */
function watchFor(change) {
  checks.add({ ...change, began: Date.now(), openLists: new Set(Object.keys(SIGNS[change.kind])) });
  tellCheck();
  askForAll();
}


/* Changes ================================================================= */

/* Whether the last change was not sent, because this device was offline */
let isUnsent = false;

/* A message about what the person has just done. They may be further down. */
function tell(text, kind) {
  notice(text, kind);
  document.getElementById('notice').scrollIntoView({ block: 'nearest' });
}

/* The portal gives the same answer for a launch that is gone and for one that
 * this person may not see any more. */
function refusalText(error, change) {
  return error.status === 404 && change.kind !== 'launch'
    ? `This launch of ${change.name} is no longer available to you.` : error.message;
}

/* Sends a change and returns the answer. Returns null if it was refused, which
 * this tells, if the answer got lost, or if the person has thought better. */
async function send(change, request) {
  if (busy.has(change.key)) return null;
  const jobsBefore = new Set((jobs ?? []).map((job) => job.id));
  busy.set(change.key, change.kind);
  isUnsent = false;
  notice('');
  draw();
  try {
    const answer = await request();
    busy.delete(change.key);
    draw();
    return answer;
  } catch (error) {
    if (error.lost) {
      watchFor({ ...change, jobsBefore });
    } else {
      busy.delete(change.key);
      isUnsent = error.unsent === true;
      tell(refusalText(error, change), kindOf(error));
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
  reveal(job.id);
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
  const position = labs.findIndex((one) => one.launch === lab.launch);
  const answer = await send({ kind: 'destroy', key: lab.launch, name: lab.name, lab, position },
    () => sendChange('/destroy', { launch: lab.launch }));
  if (answer) follow(answer.job);
}

async function extend(lab) {
  const answer = await send(
    { kind: 'extend', key: lab.launch, name: lab.name, secondsBefore: lab.seconds_left },
    () => sendChange('/extend', { launch: lab.launch }));
  if (!answer) return;
  tell(`${lab.name} has more time.`, 'ok');
  askForLabs.ask();
}

async function retry(job) {
  const requestKey = newRequestKey();
  const answer = await send({ kind: 'launch', key: job.id, name: job.lab, requestKey },
    () => sendLaunch({ ...job.retry, request_key: requestKey }));
  if (answer) follow(answer.job);
}

/* Hiding changes nothing but the list, so a lost answer needs no check: the
 * next list shows whether it is still there. */
async function dismiss(job) {
  try {
    await sendChange(`/api/jobs/${encodeURIComponent(job.id)}/dismiss`);
  } catch (error) {
    if (error.lost) tell(changeUnderCheck('If it is still here afterwards, hide it again.'), 'connection');
    else if (error.status !== 404) tell(error.message, kindOf(error));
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

/* What the open help for Remote Desktop is about: the key of the launch, the
 * names of lab and host, and the login that it shows. Null if it is closed. */
let help = null;

function prepareHelp(lab, host) {
  const { target, user, command } = rdpAccess(host);
  help = { launch: lab.launch, lab: lab.name, host: host.name, target, user };
  fillRdpHelp({ target, user, command });
}

/* The help must not go on naming a machine that is gone, or an address that
 * belongs to another one now. */
function checkHelp() {
  if (!help) return;
  if (!isRdpHelpOpen()) {
    help = null;
    return;
  }
  const isShown = document.getElementById(`lab-${help.launch}`) !== null;
  const host = isShown && labs.find((lab) => lab.launch === help.launch)
    .hosts.find((one) => one.name === help.host);
  const access = host && rdpAccess(host);
  if (access && access.target === help.target && access.user === help.user) return;

  const text = host ? `The login of ${help.host} has changed, so its help was closed. Open it again.`
    : `${help.host} of ${help.lab} is not there any more, so its help was closed.`;
  help = null;
  closeRdpHelp();
  tell(text, 'warn');
  focusTitle();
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
  const { action, job: jobId, launch, host: position, dialog } = button.dataset;
  const job = jobs?.find((one) => one.id === jobId);
  const lab = labs?.find((one) => one.launch === launch);
  const host = lab?.hosts[position];
  if (job) jobActions[action]?.(job, button);
  else if (host && dialog === 'rdp-help') prepareHelp(lab, host);
  else if (host && action === 'rdp-file') download('lab.rdp', rdpAccess(host).file);
  else if (lab) labActions[action]?.(lab);
});

document.getElementById('reload').addEventListener('click', askForAll);

window.addEventListener('online', () => {
  if (!isUnsent) return;
  isUnsent = false;
  tell('This device is online again. Nothing was sent, so try again.', 'ok');
});

/* The address can name a job: the one that the launch page has started, or the
 * one that is in the way of a launch. It may be done already. Then this page
 * says so once, and not again after a reload. */
jobInAddress = new URLSearchParams(window.location.hash.slice(1)).get('job');
if (jobInAddress) {
  lastStates.set(jobInAddress, 'running');
  window.history.replaceState(null, '', window.location.pathname + window.location.search);
}

draw();
askForAll();
