/* Jobs: what the portal does when a lab is launched or destroyed.
 *
 * What happens in a job is told by the terminal of its lab, see terminal.js. Here
 * is the rest: the words for its state, the buttons, and the panel of the
 * machines page. Nothing is called failed that nobody knows: a job can also end
 * as "not confirmed".
 *
 * Buttons carry data-action="retry" with data-job="<id>", or "hide" with
 * data-terminal="<id>"; the page that shows them listens. */

import { clockTime } from '../core/connection.js';
import { html } from '../core/dom.js';
import { duration, elapsed } from '../core/ui.js';
import { pathView } from './path.js';
import { terminalView } from './terminal.js';

/* What needs the person, or what they wait for, comes first. */
const ORDER = ['running', 'unconfirmed', 'failed', 'done'];

/** Returns the jobs in the order in which the machines page shows them. */
export function byUrgency(jobs) {
  return [...jobs].sort((one, other) => ORDER.indexOf(one.state) - ORDER.indexOf(other.state));
}

/* 72 seconds are "01:12", and an hour more is "01:01:12". */
function shortTime(seconds) {
  return duration(seconds).replace(/^00:/, '');
}

/* A machine could not be created, so this launch cannot succeed any more. It
 * still runs, because the portal removes what it has created. */
function isGivingUp(job) {
  return job.kind === 'launch' && job.state === 'running'
    && job.steps.some((step) => step.state === 'failed');
}

/** Returns the line below the name of a lab about its job, with the time. */
export function jobHeadline(job) {
  const isLaunch = job.kind === 'launch';
  switch (job.state) {
    case 'running': {
      const [word, color] = isGivingUp(job) ? ['did not start', 'bad']
        : [isLaunch ? 'starting' : 'destroying', 'warn'];
      return html`<span class="${color}">${word}</span> &nbsp;${elapsed(job.seconds)} so far`;
    }
    case 'done':
      return html`<span class="ok">${isLaunch ? 'started' : 'destroyed'}</span> &nbsp;took ${shortTime(job.seconds)}`;
    case 'failed':
      return html`<span class="bad">${isLaunch ? 'did not start' : 'not destroyed'}</span>
        &nbsp;stopped after ${shortTime(job.seconds)}`;
    default:
      return html`<span class="warn">${isLaunch ? 'not confirmed' : 'not confirmed that it is gone'}</span>${
        job.next_look && html` &nbsp;settled at ${clockTime(new Date(job.next_look))} at the earliest`}`;
  }
}

/** Returns the hosts of a job for pathView(): their states while they are known,
 * and afterwards one that says nothing about them. */
export function jobHosts(job) {
  if (job.hosts.length) return job.hosts;
  const isGone = job.kind === 'destroy' && job.state === 'done';
  return job.path.flatMap((stop) => stop.hosts ?? [])
    .map(({ name }) => ({ name, state: isGone ? 'gone' : 'ended' }));
}

/** The first line of a copied report: what it is about, for whoever gets it.
 * Returns null for a job that has nothing to report. */
export function reportTitle(job) {
  if (!['failed', 'unconfirmed'].includes(job?.state)) return null;
  return `${job.lab}${job.group ? ` for ${job.group}` : ''}, ${job.kind} of ${job.started_at}, job ${job.id}`;
}

/** Returns the button "Try again" of a job that can be launched again.
 * - isMain  true for the one job of a page where it is the main action
 * - isBusy  true while the page sends something for this job */
export function retryButton(job, { isMain = false, isBusy = false } = {}) {
  if (!job?.retry) return null;
  return html`<button class="button${isMain && ' button--main'}" type="button" data-key="retry" data-action="retry"
    data-job="${job.id}" aria-label="Try again: ${job.lab}" ${isMain && html`data-shortcut="Enter"`}
    ${isBusy && 'disabled'}>Try again${isMain && html` <kbd aria-hidden="true">Enter</kbd>`}</button>`;
}

/** Returns the button that takes what is over from the page, or nothing. */
export function hideButton(terminal, { isBusy = false } = {}) {
  if (!terminal?.can_hide) return null;
  return html`<button class="button" type="button" data-key="hide" data-action="hide" data-terminal="${terminal.id}"
    aria-label="Hide ${terminal.lab}" ${isBusy && 'disabled'}>Hide</button>`;
}

/** Whom to ask for help. An e-mail address becomes a link. */
export function contactView(contact) {
  const isAddress = /^[^\s@]+@[^\s@]+$/.test(contact);
  return html`<div class="panel__foot" data-key="contact"><p class="prose">Help: ${
    isAddress ? html`<a class="link" href="mailto:${contact}">${contact}</a>` : contact}</p></div>`;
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

/** Returns one job as a panel of the machines page. Options:
 *
 * - terminal  its terminal, with the lines
 * - isBusy    true while the page sends something for this job
 * - lastSeen  while the portal does not answer: the time of its last answer,
 *             such as "21:14" */
export function jobView(job, { terminal = null, isBusy = false, lastSeen = null } = {}) {
  const buttons = [retryButton(job, { isBusy }), hideButton(terminal, { isBusy })].filter(Boolean);
  return html`
    <section class="panel" data-key="job-${job.id}" aria-labelledby="job-${job.id}">
      <div class="panel__head">
        <div>
          <h2 id="job-${job.id}" tabindex="-1">${job.lab}</h2>
          <p class="soft">${jobHeadline(job)}${job.group && html`, for ${job.group}`}${
            lastSeen && html`<span class="warn">, last seen ${lastSeen}</span>`}</p>
        </div>
        ${buttons.length > 0 && html`<div class="actions">${buttons}</div>`}
      </div>
      ${job.path.length > 0 && html`<div class="panel__body" data-key="path">${pathView(job.path, jobHosts(job))}</div>`}
      ${terminal && terminalView({
        id: terminal.id, lab: job.lab, lines: terminal.lines, isBusy: job.state === 'running', report: reportTitle(job) })}
      ${job.staff && staffFacts(job.staff)}
    </section>`;
}
