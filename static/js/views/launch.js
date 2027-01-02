/* The launch page: the list of labs, and the one that is chosen.
 *
 * Buttons of the list carry data-lab="<name>". In the details they carry
 * data-action="all-labs", "launch" or "load-groups"; the page listens to them.
 * Both views are functions of the state that the page keeps, so what is on the
 * page never says something else than what will be sent. */

import { html } from '../core/dom.js';
import { pathView } from './path.js';

const PLACES = { proxmox: 'Proxmox', qemu: 'Proxmox', lxc: 'Proxmox', aws: 'AWS', gcp: 'Google Cloud' };

const count = (number, word) => `${number} ${word}${number === 1 ? '' : 's'}`;

/* 480 minutes: "8h" in the list and "8 hours" in the details */
function timeParts(minutes) {
  return [[1440, 'day'], [60, 'hour'], [1, 'minute']].reduce(({ rest, parts }, [size, word]) => {
    const number = Math.floor(rest / size);
    return { rest: rest % size, parts: number ? [...parts, [number, word]] : parts };
  }, { rest: minutes, parts: [] }).parts;
}

const shortTime = (minutes) => timeParts(minutes).map(([number, word]) => `${number}${word[0]}`).join(' ');
const longTime = (minutes) => timeParts(minutes).map(([number, word]) => count(number, word)).join(' ');


/* List ==================================================================== */

/** Returns the labs whose name or description holds every word of `filter`. */
export function matchingLabs(labs, filter) {
  const words = filter.toLowerCase().split(/\s+/).filter(Boolean);
  return labs.filter((lab) => {
    const text = `${lab.display_name} ${lab.description}`.toLowerCase();
    return words.every((word) => text.includes(word));
  });
}

function labEntry(lab, isChosen) {
  return html`
    <li data-key="${lab.display_name}">
      <button class="lab" type="button" data-lab="${lab.display_name}" ${isChosen && html`aria-current="true"`}>
        <span class="lab__mark" aria-hidden="true">&gt;</span>
        <span class="lab__about">${lab.display_name}<span class="prose">${lab.description}</span></span>
        <span class="lab__fact soft">${count(lab.template_count, 'host')}</span>
        <span class="lab__fact soft only-wide">${lab.runs_on?.kind}</span>
        <span class="lab__fact soft only-wide">${shortTime(lab.uptime_minutes)}</span>
      </button>
    </li>`;
}

/** Returns the list of labs. `chosen` is the name of the one in the details. */
export function labList({ labs, filter, chosen }) {
  if (!labs.length) return html`<p class="prose">There is nothing for you to launch yet.</p>`;
  const found = matchingLabs(labs, filter);
  if (!found.length) return html`<p class="prose">No lab matches "${filter.trim()}".</p>`;
  return html`<ul class="lab-list">${found.map((lab) => labEntry(lab, lab.display_name === chosen))}</ul>`;
}


/* Machines ================================================================ */

/* Memory and cores on Proxmox, the type of the provider on a cloud. What the
 * portal does not know is left out. */
function machineSize({ machine_type: type, memory, cores }) {
  return [
    type,
    memory && (memory % 1024 ? `${memory} MB memory` : `${memory / 1024} GB memory`),
    cores && count(cores, 'core'),
  ].filter(Boolean).join(', ');
}

/* For staff, a lab with several places has a size for each of them, and one
 * place may have another name for the machine. */
function machineText(machine) {
  const { alternatives = [] } = machine;
  if (!alternatives.length) return machineSize(machine);
  return [machine, ...alternatives].map((one) => [
    PLACES[one.type], machineSize(one), one.name !== machine.name && `named ${one.name}`,
  ].filter(Boolean).join(', ')).join('; or ');
}

/* One machine needs no list: its size stands behind the place it runs on. */
const isSingle = (lab) => lab.templates.length === 1 && !lab.templates[0].alternatives?.length;

function machineList(lab) {
  if (isSingle(lab)) return null;
  return html`
    <div class="panel__section">
      <h3 class="label">machines</h3>
      <ul>${lab.templates.map((machine) => html`
        <li>${machine.name} <span class="soft">${machineText(machine)}</span></li>`)}</ul>
    </div>`;
}


/* Details ================================================================= */

function facts(lab, isStaff) {
  const place = [lab.runs_on?.name, isSingle(lab) && machineSize(lab.templates[0])].filter(Boolean).join(', ');
  const desktop = lab.templates.find((machine) => machine.connect?.protocol === 'rdp');
  return html`
    <dl class="facts">
      ${lab.admin_only && html`<dt>open to</dt><dd>staff only</dd>`}
      ${lab.group_mode && !isStaff && html`<dt>for</dt><dd>your group</dd>`}
      ${place && html`<dt>runs on</dt><dd>${place}</dd>`}
      <dt>time</dt><dd>${longTime(lab.uptime_minutes)}${
        lab.extend_time_minutes > 0 && html`, <span class="soft">can be extended by ${longTime(lab.extend_time_minutes)}</span>`}</dd>
      ${lab.login && html`<dt>login</dt><dd>${lab.login}</dd>`}
    </dl>
    ${desktop && html`
      <p class="panel__section"><button class="button button--inline" type="button" data-dialog="rdp-help"
        data-user="${desktop.connect.username}">how to connect to a desktop</button></p>`}`;
}

/** Why an administrator cannot launch this group lab just for themselves, or
 * null. `hasNetworks` says whether the account has lab networks of its own.
 * The portal decides again. */
export function selfLaunchObstacle(lab, hasNetworks) {
  if (!lab.self_launch) return 'This lab needs a student group.';
  return hasNetworks ? null : 'Your account has no lab networks of its own.';
}

function groupSelect({ groups, groupsError, groupSlug }) {
  if (groupsError) {
    return html`<p class="hint bad">${groupsError}
      <button class="button button--inline" type="button" data-action="load-groups">try again</button></p>`;
  }
  return html`
    <label class="label" for="group-slug">student group</label>
    <div class="field">
      <select id="group-slug" name="group_slug" ${!groups && 'disabled'}>
        <option value="">${groups ? 'choose a group' : 'loading'}</option>
        ${(groups ?? []).map((group) => html`
          <option value="${group.name}" ${group.name === groupSlug && 'selected'}>${
            group.display_name} (${group.name})</option>`)}
      </select>
    </div>`;
}

const CHOICE_NOTES = {
  me: 'It runs under your account, on your own networks. Only administrators see it.',
  group: "It runs on the group's networks, and its members see it on My labs.",
};

/* Who a lab for groups is for. Only staff are asked. Nothing is chosen at the
 * start: a guess could put a lab on the networks of the wrong people. */
function choiceView(state) {
  const { lab, hasNetworks, choice } = state;
  const obstacle = selfLaunchObstacle(lab, hasNetworks);
  const option = (value, text, isOff) => html`
    <label class="choice__option"><input type="radio" name="deploy_for" value="${value}" ${isOff && 'disabled'}
      ${choice === value && 'checked'}>${text}</label>`;
  return html`
    <div class="panel__section">
      <h3 class="label" id="deploy-for">launch for</h3>
      <div class="choice" role="radiogroup" aria-labelledby="deploy-for" aria-describedby="deploy-for-note">
        ${option('me', 'just me', obstacle)}
        ${option('group', 'a group')}
      </div>
      <p class="hint weak" id="deploy-for-note">${CHOICE_NOTES[choice]} ${choice !== 'group' && obstacle}</p>
      ${choice === 'group' && groupSelect(state)}
    </div>`;
}

/** Returns the chosen lab with everything that launching it needs. `state` has
 *
 * - lab          the lab, as GET /templates sends it, or null
 * - isStaff      whether an administrator looks at it
 * - hasNetworks  whether their account has lab networks of its own
 * - choice       'me' or 'group' as chosen, or null
 * - groups       the student groups, or null while they are not loaded
 * - groupsError  a sentence if loading them failed
 * - groupSlug    the group that is chosen
 * - message      { text, kind, hasJob } above the button, or null
 * - isSending    true from Launch until the answer */
export function labDetail(state) {
  const { lab, isStaff, message, isSending } = state;
  if (!lab) return html``;
  return html`
    <div data-key="${lab.display_name}">
      <div class="panel__head">
        <h2 tabindex="-1">${lab.display_name}</h2>
        <button class="button only-small" type="button" data-action="all-labs">All labs</button>
      </div>
      <div class="panel__body">
        <p class="prose only-small launch__about">${lab.description}</p>
        ${facts(lab, isStaff)}
        <div class="panel__section">
          <h3 class="label">network</h3>
          ${pathView(lab.path)}
        </div>
        ${machineList(lab)}
        ${isStaff && lab.group_mode && choiceView(state)}
        <div class="panel__section">
          <div role="alert">${message && html`
            <p class="hint ${message.kind} launch__message">${message.text}${
              message.hasJob && html` <a class="link" href="/labs">See it on My labs</a>`}</p>`}</div>
          <button class="button button--main button--wide" type="button" data-action="launch"
            data-shortcut="Enter" ${isSending && 'disabled'}>${isSending ? 'Launching' : 'Launch'}
            <kbd aria-hidden="true">Enter</kbd></button>
        </div>
      </div>
    </div>`;
}
