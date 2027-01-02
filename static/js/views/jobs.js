/* Jobs: what the portal does when a lab is launched or destroyed.
 *
 * jobView() shows one job with its steps, as the portal reports them. It never
 * adds a step or a percentage, and it does not call something failed that
 * nobody knows: a job can also end as "not confirmed".
 *
 * Its buttons carry data-action="retry", "dismiss" or "copy-report" and
 * data-job="<id>"; the page that shows the job listens to them. */

import { clockTime } from '../core/connection.js';
import { html } from '../core/dom.js';
import { duration, elapsed } from '../core/ui.js';
import { pathView } from './path.js';

/** Returns the word for the state of a job. */
export function jobWord(job) {
  return {
    running: 'running', done: 'done', failed: 'failed', unconfirmed: 'not confirmed',
  }[job.state];
}

/* What needs the person, or what they wait for, comes first. */
const ORDER = ['running', 'unconfirmed', 'failed', 'done'];

/** Returns the jobs in the order in which a page shows them. */
export function byUrgency(jobs) {
  return [...jobs].sort((one, other) => ORDER.indexOf(one.state) - ORDER.indexOf(other.state));
}

/* 72 seconds are "01:12", and an hour more is "01:01:12". */
function shortTime(seconds) {
  return duration(seconds).replace(/^00:/, '');
}


/* Steps =================================================================== */

/* The word of a step and its color */
function stepWord(step, job) {
  switch (step.state) {
    case 'running': return ['now', 'warn'];
    case 'waiting': return ['next', null];
    case 'skipped': return ['skipped', null];
    /* Ended, but something is left for the portal to do */
    case 'done': return step.reason ? ['later', 'warn'] : ['done', 'ok'];
    /* It began, and nobody knows whether it ended */
    case 'unknown': return ['unclear', 'warn'];
    /* As long as the job itself is not settled, a step without an answer may
     * just as well have worked. */
    default: return job.state === 'unconfirmed' ? ['unclear', 'warn'] : ['failed', 'bad'];
  }
}

function stepText(step) {
  return step.reason ? `${step.text}: ${step.reason}` : step.text;
}

const LINE_VARIANTS = { running: ' log__line--now', waiting: ' log__line--next' };

function stepLine({ step, key }, job) {
  const [word, color] = stepWord(step, job);
  return html`
    <li class="log__line${LINE_VARIANTS[step.state]}" data-key="${key}">
      <time>${step.at !== null && shortTime(step.at)}</time>
      <span class="${color}">${word}</span>
      <span>${stepText(step)}${
        step.state === 'running' && html`<span class="log__cursor" aria-hidden="true"></span>`}</span>
    </li>`;
}

/* Gives each step a key, so that a page can change its line in place. A step has
 * no number, and another one can appear in front of it, so the key is its text.
 * The same text can occur twice, for machines of the same name: then it is the
 * first, the second and so on. */
function withKeys(steps) {
  const counts = new Map();
  return steps.map((step) => {
    const number = (counts.get(step.text) ?? 0) + 1;
    counts.set(step.text, number);
    return { step, key: `${number} ${step.text}` };
  });
}

/* Skipped steps are left out: they did not happen and will not. */
function logView(job) {
  const steps = withKeys(job.steps).filter(({ step }) => step.state !== 'skipped');
  if (!steps.length) return null;
  return html`
    <ol class="log" data-key="steps" ${job.state === 'running' && html`role="log"`} aria-label="Steps of ${job.lab}">${
      steps.map((entry) => stepLine(entry, job))}</ol>`;
}


/* Job ===================================================================== */

/* A machine could not be created, so this launch cannot succeed any more. It
 * still runs, because the portal removes what it has created. */
function isGivingUp(job) {
  return job.kind === 'launch' && job.state === 'running'
    && job.steps.some((step) => step.state === 'failed');
}

/* Below the name: what the job is doing, and its time */
function headline(job) {
  const isLaunch = job.kind === 'launch';
  switch (job.state) {
    case 'running': {
      const [word, color] = isGivingUp(job) ? ['did not start', 'bad']
        : [isLaunch ? 'starting' : 'destroying', 'warn'];
      return html`<span class="${color}">${word}</span> &nbsp;${elapsed(job.seconds)} so far`;
    }
    case 'done':
      return html`<span class="ok">done</span> &nbsp;took ${shortTime(job.seconds)}`;
    case 'failed':
      return html`<span class="bad">${isLaunch ? 'did not start' : 'not destroyed'}</span>
        &nbsp;stopped after ${shortTime(job.seconds)}`;
    default:
      return html`<span class="warn">${jobWord(job)}</span>`;
  }
}

/* The closing sentences: what is true now, and what the person can do */
function closing(job) {
  const isLaunch = job.kind === 'launch';
  const sentences = {
    running: () => {
      if (isGivingUp(job)) {
        return ['This lab will not start. The portal removes what it has created.', 'You can leave this page.'];
      }
      return isLaunch
        ? ['You can leave this page. The lab keeps starting, and its time begins when it is in your list.']
        : ['You can leave this page. The portal finishes on its own.'];
    },
    done: () => [],
    failed: () => [
      job.message,
      isLaunch && job.retry && !job.staff && 'If it fails again, send the report to your instructor.'],
    unconfirmed: () => isLaunch
      ? [job.message, `You can launch again when this is settled${
        job.next_look ? `, at ${clockTime(new Date(job.next_look))} at the earliest` : ''}.`]
      : [job.message ?? 'The portal could not confirm that this is gone.'],
  }[job.state]();
  return sentences.filter(Boolean).join(' ');
}

/* Whom to ask for help. An e-mail address becomes a link. */
function contactView(contact) {
  const isAddress = /^[^\s@]+@[^\s@]+$/.test(contact);
  return html`<p class="prose" data-key="contact">Help: ${
    isAddress ? html`<a class="link" href="mailto:${contact}">${contact}</a>` : contact}</p>`;
}

/* Only administrators get this part of a job. */
function staffFacts({ owner, starter, detail }) {
  return html`
    <div class="panel__body" data-key="staff">
      <dl class="facts">
        ${owner && html`<dt>owner</dt><dd>${owner}</dd>`}
        <dt>started by</dt><dd>${starter}</dd>
        ${detail && html`<dt>detail</dt><dd>${detail}</dd>`}
      </dl>
    </div>`;
}

function headButton(text, action, job, { isMain = false, isBusy }) {
  return html`<button class="button${isMain && ' button--main'}" type="button" data-key="${action}" data-action="${action}"
    data-job="${job.id}" aria-label="${text}: ${job.lab}" ${isMain && html`data-shortcut="Enter"`}
    ${isBusy && 'disabled'}>${text}${isMain && html` <kbd aria-hidden="true">Enter</kbd>`}</button>`;
}

/** Returns one job as a panel. Options:
 *
 * - isMain    true for the one job of a page whose "Try again" is the main action
 * - isBusy    true while the page sends something for this job
 * - lastSeen  while the portal does not answer: the time of its last answer,
 *             such as "21:14"
 * - contact   whom to ask for help, for a job that did not work, if known */
export function jobView(job, { isMain = false, isBusy = false, lastSeen = null, contact = null } = {}) {
  const text = closing(job);
  const canReport = ['failed', 'unconfirmed'].includes(job.state);
  return html`
    <section class="panel" data-key="job-${job.id}" aria-labelledby="job-${job.id}">
      <div class="panel__head">
        <div>
          <h2 id="job-${job.id}" tabindex="-1">${job.lab}</h2>
          <p class="soft">${headline(job)}${job.group && html`, for ${job.group}`}${
            lastSeen && html`<span class="warn">, last seen ${lastSeen}</span>`}</p>
        </div>
        ${(job.retry || job.can_dismiss) && html`
          <div class="actions">
            ${job.retry && headButton('Try again', 'retry', job, { isMain, isBusy })}
            ${job.can_dismiss && headButton('Hide', 'dismiss', job, { isBusy })}
          </div>`}
      </div>
      ${job.hosts.length > 0 && html`<div class="panel__body" data-key="path">${pathView(job.path, job.hosts)}</div>`}
      ${logView(job)}
      ${job.staff && staffFacts(job.staff)}
      ${(text || canReport) && html`
        <div class="panel__foot" data-key="foot">
          <p class="prose">${text}</p>
          ${canReport && contact && contactView(contact)}
          ${canReport && html`<button class="button button--inline" type="button" data-action="copy-report"
            data-job="${job.id}" aria-label="copy report of ${job.lab}">copy report</button>`}
        </div>`}
    </section>`;
}

/** Returns the sentence for a job that is done, which then leaves the page.
 * `isListed` says whether the lab of a launch is in a list that is newer than
 * the end of the job: it may have been destroyed since, on another device. */
export function doneSentence(job, isListed) {
  if (job.kind === 'destroy') {
    const left = job.steps.filter((step) => step.reason).map((step) => ` Not done yet: ${stepText(step)}.`);
    return `${job.lab} is gone.${left.join('')}`;
  }
  if (!isListed) return `The launch of ${job.lab} has finished, but the lab is not in your list any more.`;
  /* Without hosts, the portal has found the lab and created nothing. */
  return job.hosts.length
    ? `${job.lab} is in your list, and its time is running.`
    : `${job.lab} was there already, so nothing was created.`;
}


/* Report ================================================================== */

/** Returns the text that "copy report" copies, for a message to the person who
 * runs the labs. It holds what a student sees of the job and nothing more. */
export function jobReport(job) {
  const steps = job.steps.map((step) => [
    (step.at === null ? '' : shortTime(step.at)).padEnd(8),
    stepWord(step, job)[0].padEnd(8),
    stepText(step),
  ].join(' '));
  return [
    `lab:     ${job.lab}${job.group ? ` (for ${job.group})` : ''}`,
    `job:     ${job.kind} ${job.id}`,
    `started: ${job.started_at}`,
    `state:   ${jobWord(job)}`,
    ...(job.message ? [`message: ${job.message}`] : []),
    '',
    ...steps,
  ].join('\n');
}
