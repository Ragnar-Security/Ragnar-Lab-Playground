/* The page "My labs": one panel per lab, from its launch until after its end. At
 * the top its name, state and time, then the map, then the terminal with all
 * that has happened to it, then one row per host with the address and a first
 * command.
 *
 * Buttons carry data-action="extend" or "destroy" with data-launch="<key>", and
 * those of jobs.js and terminal.js. The buttons for a desktop have data-host as
 * well, the position of the host in the lab: a name does not always come back
 * from an attribute as it was.
 * The words come from what the portal knows. What it does not know is called
 * unknown, and a command is never guessed. */

import { externalUrl, html } from '../core/dom.js';
import { copyButton, countdown, endsSoon, noticeView, rowButton, table } from '../core/ui.js';
import {
  contactView, hideButton, jobHeadline, jobHosts, reportTitle, retryButton,
} from './jobs.js';
import { hostState, networkName, pathView } from './path.js';
import { rdpAccess } from './rdp.js';
import { terminalView } from './terminal.js';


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

/* Below the name of a running lab: its state and the time left */
function labHeadline(lab) {
  const isReplaced = lab.notices.some((notice) => notice.kind === 'replaced');
  const [word, color] = LAB_STATES[lab.state];
  let time = null;
  if (lab.until_game_ends) time = html`until the game ends`;
  else if (lab.state !== 'being_removed' && !isReplaced && lab.seconds_left !== null) {
    if (lab.seconds_left <= 0) return html`<span class="warn">time is up, being removed</span>`;
    const left = html`${countdown(lab.seconds_left)} left`;
    time = endsSoon(lab.seconds_left) ? html`<span class="warn">${left}, ends soon</span>` : left;
  }
  return html`<span class="${color}">${word}</span>${isReplaced && ', replaced'}${time && html` &nbsp;${time}`}`;
}

function labButtons(lab, { isMain, busy }) {
  if (!lab.can_extend && !lab.can_destroy) return null;
  return html`
    <button class="button${isMain && ' button--main'}" type="button" data-key="extend" data-action="extend"
      data-launch="${lab.launch}" aria-label="Extend ${lab.name}" ${(!lab.can_extend || busy) && 'disabled'}
      ${!lab.can_extend && html`title="Possible in the last hour"`}
      ${isMain && html`data-shortcut="Enter"`}>${busy === 'extend' ? 'Extending' : 'Extend'}${
        isMain && html` <kbd aria-hidden="true">Enter</kbd>`}</button>
    ${lab.can_destroy && html`<button class="button" type="button" data-key="destroy" data-action="destroy" aria-haspopup="dialog"
      data-launch="${lab.launch}" aria-label="Destroy ${lab.name}" ${busy && 'disabled'}>${
        busy === 'destroy' ? 'Destroying' : 'Destroy'}</button>`}`;
}


/* Panel =================================================================== */

/* Everything the portal says about one lab:
 *
 * - id        the id of its terminal, which is the same from the first second of
 *             the launch until after the end
 * - terminal  with its lines, or null while it is not loaded
 * - job       the newest launch or destroy, or null
 * - lab       as long as it is listed, and nothing says that it is over
 * - isEnded   it did not start, or it is gone */
function subjects({ terminals, jobs, labs }) {
  const ids = new Set([...(terminals ?? []), ...(labs ?? []).map((lab) => ({ id: lab.terminal }))].map(({ id }) => id));
  return [...ids].map((id) => {
    const terminal = (terminals ?? []).find((one) => one.id === id) ?? null;
    /* The list of labs can be older than the end of this one. */
    const isEnded = terminal?.ended ?? false;
    return {
      id,
      terminal,
      isEnded,
      job: (jobs ?? []).find((one) => one.terminal === id) ?? null,
      lab: (!isEnded && (labs ?? []).find((one) => one.terminal === id)) || null,
    };
  });
}

const isRunning = (job, kind) => job?.state === 'running' && (!kind || job.kind === kind);

/* While a lab starts, its job says more than the lab, which can be listed a
 * moment before the launch has ended. */
const isUsable = ({ lab, job }) => lab !== null && !isRunning(job);

function headline(subject) {
  const { job, lab, isEnded } = subject;
  if (isUsable(subject)) {
    const isLeft = job?.kind === 'destroy' && ['failed', 'unconfirmed'].includes(job.state);
    return html`${labHeadline(lab)}${isLeft && html`<span class="warn">, ${
      job.state === 'failed' ? 'not destroyed' : 'not confirmed that it is gone'}</span>`}`;
  }
  /* It can have ended without a job, for example when its time was up. */
  const isToldByJob = job && !(isEnded && job.kind === 'launch' && job.state === 'done');
  return isToldByJob ? jobHeadline(job) : html`<span class="soft">${isEnded ? 'gone' : 'not in the list right now'}</span>`;
}

/* The map stays where it is from the launch to the end; only the states of the
 * hosts change. */
function mapView({ job, lab }) {
  if (!lab) return job && pathView(job.path, jobHosts(job));
  if (isRunning(job, 'launch')) return pathView(job.path, job.hosts);
  const isGoing = isRunning(job, 'destroy');
  return pathView(lab.path, isGoing ? lab.hosts.map(({ name }) => ({ name, state: 'destroying' })) : lab.hosts);
}

/* `lastSeen` is the time of the last answer, while there is no newer one. */
function panelView(subject, { isMain, busy, checking, contact, lastSeen }) {
  const { id, terminal, job, lab, isEnded } = subject;
  const name = terminal?.lab ?? lab.name;
  const group = terminal ? terminal.group : lab.group;
  const isDestroying = isRunning(job, 'destroy');
  const buttons = [
    lab && (isUsable(subject) || isDestroying)
      && labButtons(lab, { isMain, busy: isDestroying ? 'destroy' : busy[lab.launch] }),
    retryButton(job, { isMain, isBusy: job?.id in busy }),
    hideButton(terminal, { isBusy: id in busy }),
  ].filter(Boolean);
  const map = mapView(subject);
  const report = isUsable(subject) ? null : reportTitle(job);

  return html`
    <section class="panel" data-key="lab-${id}" aria-labelledby="lab-${id}">
      <div class="panel__head">
        <div>
          <h2 id="lab-${id}" tabindex="-1">${name}</h2>
          <p class="soft">${headline(subject)}${group && html`, for ${group}`}${
            isUsable(subject) && lab.managed_by_staff && ', managed by staff'}${
            lab && checking.includes(lab.launch) && html`<span class="warn">, checking</span>`}${
            lastSeen && !isEnded && html`<span class="warn">, last seen ${lastSeen}</span>`}</p>
        </div>
        ${buttons.length > 0 && html`<div class="actions">${buttons}</div>`}
      </div>
      ${map && html`
        <div class="panel__body" data-key="map">
          ${map}
          ${isUsable(subject) && html`${lab.notices.map((notice) => html`<p class="prose lab__note">${notice.text}</p>`)}
            ${lab.access_note && html`<p class="prose lab__note">${lab.access_note}</p>`}`}
        </div>`}
      ${terminal && terminalView({
        id, lab: name, lines: terminal.lines, isBusy: isRunning(job), report })}
      ${isUsable(subject) && hostTable(lab)}
      ${report && contact && contactView(contact)}
    </section>`;
}


/* Page ==================================================================== */

/* The one main action of the page: try again what failed, otherwise extend the
 * lab that ends first. */
function mainSubject(all) {
  const canEnd = (one) => isUsable(one) && one.lab.can_extend && endsSoon(one.lab.seconds_left);
  return all.find((one) => one.job?.retry)
    ?? all.filter(canEnd).sort((one, other) => one.lab.seconds_left - other.lab.seconds_left)[0];
}

/** Returns the whole page. `state` has
 *
 * - terminals  those of GET /api/jobs, each with all its lines, in the order of
 *              the page; null while they are not loaded
 * - jobs       the jobs of the same answer, the newest first, or null
 * - labs       the labs of GET /api/labs, or null
 * - busy       what the page waits for, by the id of a job or a terminal or the
 *              key of a launch
 * - checking   the keys of the launches whose destroy got no answer
 * - contact    whom to ask for help, or null
 * - problem    { text, kind } if the last question got no answer or an error
 * - lastSeen   the time of the last answer, while there is no newer one */
export function labsPage({
  terminals, jobs, labs, busy = {}, checking = [], contact = null, problem = null, lastSeen = null,
}) {
  const all = subjects({ terminals, jobs, labs });
  const main = mainSubject(all);
  const isLoading = !problem && (!jobs || !labs);
  const isEmpty = jobs && labs && !all.length;

  return html`
    <div data-key="problem" role="status">${problem && noticeView(problem.text, problem.kind)}</div>
    ${all.map((one) => panelView(one, { isMain: one === main, busy, checking, contact, lastSeen }))}
    ${isLoading && html`<p class="soft labs__line" data-key="loading">Loading your labs.</p>`}
    ${isEmpty && html`<p class="prose" data-key="empty">You have no labs.
      <a class="link" href="/launch">Launch one</a></p>`}`;
}
