/* The page that runs a game: what /koth/api/games/current answers becomes
 * markup, and forms become requests. pages/koth_manage.js puts it on the page.
 *
 * Buttons carry data-action, switches data-setting. `busy` is the word for what
 * the portal is doing right now ("ending"), or null; nothing else can be
 * started meanwhile. */

import { formFields } from '../core/dialog.js';
import { html } from '../core/dom.js';
import { countdown, rowButton, table } from '../core/ui.js';
import { teamName } from './koth.js';

const STATUS = {
  draft: ['draft', 'warn'],
  deploying: ['deploying', 'warn'],
  active: ['running', 'ok'],
};

const SWITCHES = [
  ['show_scoreboard', 'Show the scoreboard to players'],
  ['show_network_map', 'Show the hosts to players'],
  ['pause_other_deployments', 'Pause all other launches until the game ends'],
];

const plural = (count, one) => `${count} ${one}${count === 1 ? '' : 's'}`;


/* Game ==================================================================== */

function actionButton(text, action, { kind = '', busy, opensDialog = true }) {
  return html`<button class="button ${kind}" type="button" data-key="${action}" data-action="${action}" ${
    opensDialog && html`aria-haspopup="dialog"`} ${busy && 'disabled'}>${text}</button>`;
}

function gameActions(status, busy) {
  if (status === 'draft') {
    return html`
      ${actionButton('Deploy', 'deploy', { kind: 'button--main', busy })}
      ${actionButton('Delete draft', 'delete', { kind: 'button--danger', busy })}`;
  }
  if (status === 'deploying') {
    return actionButton('Force reset', 'force-reset', { kind: 'button--danger', busy });
  }
  return html`
    <form class="extend" data-key="extend" data-form="extend">
      <div class="field">
        <input name="minutes" type="number" min="1" value="15" required aria-label="minutes to add">
        <button class="button button--inline" ${busy && 'disabled'}>add minutes</button>
      </div>
    </form>
    ${actionButton('Refresh addresses', 'refresh-ips', { busy, opensDialog: false })}
    ${actionButton('Redeploy', 'redeploy', { busy })}
    ${actionButton('End game', 'end', { kind: 'button--danger', busy })}`;
}

function gameNote({ status, is_active: wasActive }, isCutOff) {
  if (status === 'draft') return 'Deploy copies the machines of the lab onto these VLANs and starts the game.';
  if (status !== 'deploying') return null;
  if (isCutOff) {
    return 'Nothing works on this deploy any more, for example because the portal was restarted. Force reset '
      + 'destroys the machines it has left and makes the game a draft again. Teams, tokens, flags and scores stay.';
  }
  return `The machines are being copied, usually one to three minutes for each. This page changes by itself when they are ready.${
    wasActive ? ' Scores stay.' : ''} Force reset is for a deploy that was cut off, for example by a restart of the portal.`;
}

/** The current game: its state, what can be done with it, its facts and, while
 * it runs, its switches. `secondsLeft` is null for a game without an end;
 * `lastSeen` is the time of the last answer, while the portal does not answer. */
export function gameView(
  { game, teams, boxes, deploy_is_alive: isAlive }, { secondsLeft = null, busy = null, lastSeen = null } = {}) {
  const isRunning = game.status === 'active';
  const isCutOff = game.status === 'deploying' && !isAlive;
  let [word, kind] = STATUS[game.status];
  if (isCutOff) [word, kind] = ['deploy cut off', 'bad'];
  if (busy) [word, kind] = [busy, 'warn'];
  const note = gameNote(game, isCutOff);
  return html`
    <div class="panel__head">
      <div>
        <h2 tabindex="-1">${game.name}</h2>
        <p class="soft"><span class="${kind}">${word}</span> &nbsp;${
          isRunning && (secondsLeft === null ? 'no time limit, ' : html`${countdown(secondsLeft)} left, `)}${
          plural(teams.length, 'team')}${isRunning && `, ${plural(boxes.length, 'host')}`}${
          lastSeen && html`<span class="warn">, last seen ${lastSeen}</span>`}</p>
      </div>
      <div class="actions">${gameActions(game.status, busy)}</div>
    </div>
    <div class="panel__body">
      ${note && html`<p class="prose" data-key="note">${note}</p>`}
      <dl class="facts ${note && 'panel__section'}" data-key="facts">
        <dt>lab</dt><dd>${game.deployment_group_name}</dd>
        <dt>VLANs</dt><dd>external ${game.entry_vlan_tag}, internal ${game.internal_vlan_tag}</dd>
        <dt>time</dt><dd>${game.duration_minutes === null ? 'no limit' : plural(game.duration_minutes, 'minute')}${
          game.ends_at && `, until ${new Date(game.ends_at).toLocaleString()}`}</dd>
        <dt>round</dt><dd>${game.scoring_iteration}</dd>
      </dl>
    </div>
    ${isRunning && html`
      <ul class="options" data-key="switches">${SWITCHES.map(([name, text]) => html`
        <li><label class="check"><input type="checkbox" data-setting="${name}" ${game[name] && 'checked'} ${busy && 'disabled'}><span>${text}</span></label></li>`)}
      </ul>`}`;
}


/* Scoring ================================================================= */

/** How the portal finds out who holds a host. One form for the three values. */
export function scoringView(game, { busy = null } = {}) {
  const modes = [
    ['both', 'listener or file'],
    ['beacon', 'listener only'],
    ['file', 'file only'],
  ];
  return html`
    <div class="form-row">
      <div>
        <label class="label" for="scan-interval">check the hosts every (seconds)</label>
        <div class="field"><input id="scan-interval" name="scan_interval_sec" type="number" min="1" max="3600" value="${game.scan_interval_sec}" required></div>
      </div>
      <div>
        <label class="label" for="claim-mode">teams claim a host with</label>
        <div class="field"><select id="claim-mode" name="claim_mode">${modes.map(([value, text]) => html`
          <option value="${value}" ${game.claim_mode === value && 'selected'}>${text}</option>`)}</select></div>
      </div>
      <div>
        <label class="label" for="claim-port">port of the listener</label>
        <div class="field"><input id="claim-port" name="claim_port" type="number" min="1024" max="65535" value="${game.claim_port}" required></div>
      </div>
    </div>
    <p class="hint weak">A check reads the claims, tries the services and counts the points. A running listener counts before the file. Files cost the lab server one request per host and check, listeners none.</p>
    <p class="panel__section"><button class="button" ${busy && 'disabled'}>Save</button></p>`;
}

/** The body of the PATCH for the scoring form. */
export function scoringChanges(values) {
  return {
    scan_interval_sec: Number(values.scan_interval_sec),
    claim_mode: values.claim_mode,
    claim_port: Number(values.claim_port),
  };
}


/* Secrets ================================================================= */

/* Shows or hides the secret of one row. Its word changes, and rowButton() would
 * take that for another button, which loses the focus. */
function secretButton(isShown, name, action, id) {
  const word = isShown ? 'hide' : 'show';
  return html`<button class="button button--inline" data-key="secret" type="button" aria-label="${word} ${name}" data-action="${action}" data-id="${id}">${word}</button>`;
}


/* Flags =================================================================== */

/** The flags. Values are hidden, because this page may be on a projector;
 * `shown` holds the ids of those that staff have asked for. */
export function flagsView(flags, shown = []) {
  return table({
    label: 'Flags',
    rows: flags,
    rowKey: (flag) => flag.id,
    empty: 'This game has no flags yet.',
    columns: [
      { head: 'name', cell: (flag) => flag.name },
      { head: 'host', class: 'soft', cell: (flag) => flag.box_name ?? 'any' },
      {
        head: 'value',
        cell: (flag) => (shown.includes(flag.id) ? html`<code>${flag.value}</code>` : html`<span class="weak">hidden</span>`),
      },
      { head: 'points', class: 'num', cell: (flag) => flag.points },
      {
        head: 'actions',
        class: 'row-actions',
        cell: (flag) => html`
          ${secretButton(shown.includes(flag.id), `the value of ${flag.name}, flag ${flag.id}`, 'show-flag', flag.id)}
          ${rowButton('edit', `${flag.name}, flag ${flag.id}`, { action: 'edit-flag', id: flag.id }, { opensDialog: true })}
          ${rowButton('remove', `${flag.name}, flag ${flag.id}`, { action: 'remove-flag', id: flag.id }, { opensDialog: true })}`,
      },
    ],
  });
}

/** The fields to add a flag or to change `flag`. Before the first deploy there
 * are no hosts to choose from. */
export function flagFields(boxes, flag = null) {
  const text = { autocomplete: 'off', autocapitalize: 'none', spellcheck: 'false' };
  return [
    { name: 'name', label: 'name', value: flag?.name ?? '', required: true, attributes: { ...text, maxlength: 100 } },
    { name: 'value', label: 'value', value: flag?.value ?? '', required: true, hint: 'What a team has to submit.', attributes: text },
    { name: 'points', label: 'points', type: 'number', value: flag?.points ?? '', required: true, attributes: { min: 0, step: 'any' } },
    {
      name: 'box_id',
      label: 'host',
      type: 'select',
      value: flag?.box_id ?? '',
      options: [{ value: '', label: 'any' }, ...boxes.map((box) => ({ value: box.id, label: box.name }))],
      hint: boxes.length ? undefined : 'The hosts can be chosen after the first deploy.',
    },
  ];
}

/** The request for what was filled in. */
export function flagChanges(values) {
  return {
    name: values.name.trim(),
    value: values.value.trim(),
    points: Number(values.points),
    box_id: values.box_id === '' ? null : Number(values.box_id),
  };
}

const SAMPLE_FLAGS = `- name: "Mail spool"
  value: "the text that teams submit"
  points: 10
  box_name: "mail"   # leave it out for any host

- name: "First steps"
  value: "another text"
  points: 5`;

/** The dialog to upload many flags at once, with the format of the file. */
export function uploadView() {
  return html`
    <p class="prose">Adds every flag in a file. If one of them is wrong, none is added.</p>
    ${formFields([{ name: 'file', label: 'file', type: 'file', required: true, attributes: { accept: '.yaml,.yml' } }])}
    <p class="label">format</p>
    <pre class="sample">${SAMPLE_FLAGS}</pre>`;
}


/* Teams =================================================================== */

/** The teams and their tokens, hidden like the flags. */
export function teamsView(teams, shown = []) {
  return table({
    label: 'Teams',
    rows: teams,
    rowKey: (team) => team.id,
    empty: 'No teams are in this game.',
    columns: [
      { head: 'team', cell: (team) => teamName(team) },
      {
        head: 'token',
        cell: (team) => (shown.includes(team.id) ? html`<code>${team.submission_token}</code>` : html`<span class="weak">hidden</span>`),
      },
      {
        head: 'actions',
        class: 'row-actions',
        cell: (team) => html`
          ${secretButton(shown.includes(team.id), `the token of ${team.display_name}`, 'show-token', team.id)}
          ${rowButton('copy', `the token of ${team.display_name}`, { action: 'copy-token', id: team.id })}
          ${rowButton('new token', `for ${team.display_name}`, { action: 'rotate-token', id: team.id }, { opensDialog: true })}`,
      },
    ],
  });
}


/* New game ================================================================ */

/** The form for a new game: the labs that can host one, and the groups that can
 * play. */
export function newGameView(labs, groups) {
  const vlan = (name, label) => html`
    <div>
      <label class="label" for="${name}">${label}</label>
      <div class="field"><input id="${name}" name="${name}" type="number" min="2" max="4094" required></div>
    </div>`;
  return html`
    <div class="form-row">
      <div>
        <label class="label" for="game-name">name</label>
        <div class="field"><input id="game-name" name="name" required maxlength="100" autocomplete="off"></div>
      </div>
      <div>
        <label class="label" for="game-lab">lab</label>
        <div class="field"><select id="game-lab" name="deployment_group_name" required>
          <option value="">choose a lab</option>${labs.map((lab) => html`<option value="${lab.display_name}">${lab.display_name}</option>`)}
        </select></div>
        ${!labs.length && html`<p class="hint warn">No lab in the catalog has koth_mode: true, so there is nothing to play on.</p>`}
      </div>
      <div>
        <label class="label" for="game-minutes">minutes</label>
        <div class="field"><input id="game-minutes" name="duration_minutes" type="number" min="1" placeholder="no limit"></div>
      </div>
      ${vlan('entry_vlan_tag', 'external VLAN')}
      ${vlan('internal_vlan_tag', 'internal VLAN')}
    </div>
    <fieldset class="teams">
      <legend class="label">teams</legend>
      ${groups.length ? html`
        <div class="team-choice">${groups.map((group) => html`
          <label class="check"><input type="checkbox" name="team" value="${group.id}"><span>${group.display_name}</span></label>`)}
        </div>` : html`<p class="hint warn">There are no groups yet, and a team is a group. <a class="link" href="/groups">Create one first.</a></p>`}
    </fieldset>
    <p class="hint weak">This creates a draft. Nothing runs until you deploy it.</p>
    <p class="panel__section"><button class="button button--main">Create draft</button></p>`;
}

/** The request for a new game. No minutes means no limit. */
export function newGame(values, teamIds) {
  return {
    name: values.name.trim(),
    deployment_group_name: values.deployment_group_name,
    entry_vlan_tag: Number(values.entry_vlan_tag),
    internal_vlan_tag: Number(values.internal_vlan_tag),
    duration_minutes: values.duration_minutes ? Number(values.duration_minutes) : null,
    team_group_ids: teamIds,
  };
}
