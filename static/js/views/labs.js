/* The page "My labs": first what the portal is doing, then the running labs, one
 * panel each with its time, its network path, and one row per host with the
 * address and a first command.
 *
 * Buttons carry data-action="extend" or "destroy" with data-launch="<key>". The
 * buttons for a desktop have data-host as well, the position of the host in the
 * lab: a name does not always come back from an attribute as it was.
 * The words come from what the portal knows. What it does not know is called
 * unknown, and a command is never guessed. */

import { externalUrl, html } from '../core/dom.js';
import { copyButton, countdown, endsSoon, noticeView, rowButton, table } from '../core/ui.js';
import { byUrgency, jobView } from './jobs.js';
import { hostState, networkName, pathView } from './path.js';
import { rdpAccess } from './rdp.js';


/* Hosts =================================================================== */

/* Whatever the first command is: a desktop is easiest with its .rdp file. */
function rdpView(host, lab) {
  const access = rdpAccess(host);
  if (!access) return null;
  if (access.problem) return html`<p class="hint bad">${access.problem}</p>`;
  const data = { launch: lab.launch, host: lab.hosts.indexOf(host) };
  return html`
    <div class="actions host__rdp" data-key="rdp">
      ${rowButton('open .rdp', host.name, { action: 'rdp-file', ...data })}
      ${rowButton('copy address', host.name, { copy: access.target })}
      ${rowButton('how to connect', host.name, { dialog: 'rdp-help', ...data })}
    </div>`;
}


/* The address, and a word if the machine is not known to run. Hosts behind the
 * first network say so, because they cannot be reached from everywhere. */
function addressCell(host) {
  const { word, color } = hostState(host.state);
  const isInner = host.networks && !host.entry;
  return html`
    ${host.address}
    ${host.state !== 'up' && html`<span class="${color ?? 'weak'}">${word}</span>`}
    ${isInner && html`<span class="weak">${networkName(host.networks[0])}</span>`}`;
}

/* What the portal knows about the login when there is no command */
function loginFact({ state, masked, connect }) {
  if (state === 'broken') return 'This machine has a problem. Tell your instructor.';
  if (masked) return 'The address is hidden in this lab.';
  if (!connect) return 'No login known.';
  if (connect.protocol === 'none') return 'No login.';
  if (['http', 'https'].includes(connect.protocol)) return `A website (${connect.protocol}).`;
  return `Login with ${connect.protocol}${connect.username ? ` as ${connect.username}` : ''}.`;
}

function startCell(host, lab) {
  const { start } = host;
  const url = ['http', 'https'].includes(start?.kind) ? externalUrl(start.command) : null;
  return html`
    ${start
      ? html`<div class="command" data-key="command"><code>${start.command}</code>
          <div class="actions">
            ${url && html`<a class="button button--inline" data-key="open" href="${url}" target="_blank"
              rel="noopener noreferrer" aria-label="open ${host.name}">open</a>`}
            ${copyButton(start.command)}
          </div></div>`
      : html`<p class="hint weak host__login">${loginFact(host)}</p>`}
    ${start && host.through && html`<p class="hint weak">from ${host.through}</p>`}
    ${rdpView(host, lab)}`;
}

function hostTable(lab) {
  return table({
    label: `Hosts of ${lab.name}`,
    rows: lab.hosts,
    rowKey: (host) => host.name,
    columns: [
      { head: 'host', cell: (host) => host.name },
      { head: 'address', cell: addressCell, class: 'host__address' },
      { head: 'start here', cell: (host) => startCell(host, lab), class: 'host__start' },
    ],
    empty: 'This lab has no hosts.',
  });
}


/* Lab ===================================================================== */

const LAB_STATES = {
  up: ['up', 'ok'],
  partly: ['partly up', 'warn'],
  off: ['off', 'warn'],
  unknown: ['unknown', 'warn'],
  being_removed: ['being removed', 'warn'],
};

/* Below the name: state, time left, whose it is, and who manages it */
function headline(lab, isChecking) {
  const isReplaced = lab.notices.some((notice) => notice.kind === 'replaced');
  const checking = isChecking && html`<span class="warn">, checking</span>`;
  const [word, color] = LAB_STATES[lab.state];
  let time = null;
  if (lab.until_game_ends) time = html`until the game ends`;
  else if (lab.state !== 'being_removed' && !isReplaced && lab.seconds_left !== null) {
    if (lab.seconds_left <= 0) return html`<span class="warn">time is up, being removed</span>${checking}`;
    const left = html`${countdown(lab.seconds_left)} left`;
    time = endsSoon(lab.seconds_left) ? html`<span class="warn">${left}, ends soon</span>` : left;
  }
  return html`<span class="${color}">${word}</span>${isReplaced && ', replaced'}${time && html` &nbsp;${time}`}${
    lab.group && html`, for ${lab.group}`}${lab.managed_by_staff && ', managed by staff'}${checking}`;
}

function actions(lab, { isMain, busy }) {
  if (!lab.can_extend && !lab.can_destroy) return null;
  return html`
    <div class="actions">
      <button class="button${isMain && ' button--main'}" type="button" data-key="extend" data-action="extend"
        data-launch="${lab.launch}" aria-label="Extend ${lab.name}" ${(!lab.can_extend || busy) && 'disabled'}
        ${!lab.can_extend && html`title="Possible in the last hour"`}
        ${isMain && html`data-shortcut="Enter"`}>${busy === 'extend' ? 'Extending' : 'Extend'}${
          isMain && html` <kbd aria-hidden="true">Enter</kbd>`}</button>
      ${lab.can_destroy && html`<button class="button" type="button" data-key="destroy" data-action="destroy" aria-haspopup="dialog"
        data-launch="${lab.launch}" aria-label="Destroy ${lab.name}" ${busy && 'disabled'}>${
          busy === 'destroy' ? 'Destroying' : 'Destroy'}</button>`}
    </div>`;
}

/** Returns one running lab as a panel. Options:
 *
 * - isMain      true for the one lab of a page whose "Extend" is the main action
 * - busy        'extend' or 'destroy' while the page waits for the answer to that
 * - isChecking  true while nobody knows whether a destroy has begun
 * - lastSeen    while the portal does not answer: the time of its last answer */
export function labView(lab, { isMain = false, busy = null, isChecking = false, lastSeen = null } = {}) {
  return html`
    <section class="panel" data-key="lab-${lab.launch}" aria-labelledby="lab-${lab.launch}">
      <div class="panel__head">
        <div>
          <h2 id="lab-${lab.launch}" tabindex="-1">${lab.name}</h2>
          <p class="soft">${headline(lab, isChecking)}${lastSeen && html`<span class="warn">, last seen ${lastSeen}</span>`}</p>
        </div>
        ${actions(lab, { isMain, busy })}
      </div>
      <div class="panel__body">
        ${pathView(lab.path, lab.hosts)}
        ${lab.notices.map((notice) => html`<p class="prose lab__note">${notice.text}</p>`)}
        ${lab.access_note && html`<p class="prose lab__note">${lab.access_note}</p>`}
      </div>
      ${hostTable(lab)}
    </section>`;
}


/* Page ==================================================================== */

/* The one main action of the page: try again what failed, otherwise extend the
 * lab that ends first. Returns the job or the lab, or undefined. */
function mainAction(jobs, labs) {
  return jobs.find((job) => job.retry)
    ?? labs.filter((lab) => lab.can_extend && endsSoon(lab.seconds_left))
      .sort((one, other) => one.seconds_left - other.seconds_left)[0];
}

/** Returns the whole page. `state` has
 *
 * - jobs      the jobs of GET /api/jobs, or null while they are not loaded
 * - labs      the labs of GET /api/labs, or null
 * - ending    ids of jobs that are done, but the labs are from before that.
 *             They stay until the list is new, so that a lab never is in
 *             neither of the two.
 * - busy      what the page waits for, by the id of a job or the key of a launch
 * - checking  the keys of the launches whose destroy got no answer
 * - contact   whom to ask for help, or null
 * - problem   { text, kind } if the last question got no answer or an error
 * - jobsSeen  the time of the last answer about jobs, while there is no newer
 * - labsSeen  one, and the same for the labs; otherwise null */
export function labsPage({
  jobs, labs, ending = [], busy = {}, checking = [], contact = null, problem = null,
  jobsSeen = null, labsSeen = null,
}) {
  const isListed = (job) => (labs ?? []).some((lab) => lab.launch === job.launch);
  /* A launch that is done gives way to its lab as soon as that is listed. */
  const isOver = (job) => job.state === 'done'
    && (!ending.includes(job.id) || (job.kind === 'launch' && isListed(job)));
  const shownJobs = byUrgency((jobs ?? []).filter((job) => !isOver(job)));
  /* While the portal still works on a lab, its job says more than its panel. That
   * is so for a destroy, and for the last moments of a launch: the lab is listed
   * already, and the job has not ended yet. */
  const inWork = shownJobs
    .filter((job) => ['running', 'done'].includes(job.state)).map((job) => job.launch);
  const shownLabs = (labs ?? []).filter((lab) => !inWork.includes(lab.launch));
  const main = mainAction(shownJobs, shownLabs);
  const isLoading = !problem && (!jobs || !labs);
  const isEmpty = jobs && labs && !shownJobs.length && !shownLabs.length;

  return html`
    <div data-key="problem" role="status">${problem && noticeView(problem.text, problem.kind)}</div>
    ${shownJobs.map((job) => jobView(job, {
      isMain: job === main, isBusy: job.id in busy, lastSeen: jobsSeen, contact }))}
    ${shownLabs.map((lab) => labView(lab, {
      isMain: lab === main, busy: busy[lab.launch], isChecking: checking.includes(lab.launch),
      lastSeen: labsSeen }))}
    ${isLoading && html`<p class="soft labs__line" data-key="loading">Loading your labs.</p>`}
    ${isEmpty && html`<p class="prose" data-key="empty">You have no labs.
      <a class="link" href="/launch">Launch one</a></p>`}`;
}
