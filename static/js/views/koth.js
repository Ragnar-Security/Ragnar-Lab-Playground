/* The player page of a game: /koth/api/state, the viewer's team and the events
 * of the stream become markup or text. pages/koth.js puts it on the page. */

import { html } from '../core/dom.js';
import { table } from '../core/ui.js';
import { mapView } from './koth_map.js';

/* Used where the portal does not say which file a host has: while staff hide
 * the hosts. They are the usual ones, as docs/KING_OF_THE_HILL.md names them. */
const USUAL_CLAIM_FILES = { linux: '/koth/claim', windows: 'C:\\koth\\claim' };

/** Name of a team in its color. */
export function teamName(team) {
  return html`<span class="team" data-team="${team.color}">${team.display_name}</span>`;
}


/* Hosts =================================================================== */

/** The map, or the reason why there is none. */
export function hostsView(state, { team, access }) {
  const isHidden = state.hidden.network_map;
  const hasHosts = state.boxes.length > 0;
  let note = null;
  if (state.game.status !== 'active') note = 'The hosts are being set up again. The game goes on when they are ready.';
  else if (isHidden && !team) note = 'Staff have hidden the hosts.';
  else if (isHidden && !hasHosts) note = 'Staff have hidden the hosts. A host appears here when your team holds it.';
  else if (isHidden) note = 'Staff have hidden the hosts. You see the ones your team holds.';
  else if (!hasHosts) note = 'There are no hosts right now.';
  return html`
    ${note && html`<p class="panel__body prose">${note}</p>`}
    ${hasHosts && mapView(state, access)}`;
}


/* Score =================================================================== */

/** The scoreboard, best team first. While staff hide it, only the viewer's own
 * team is in the answer, and nobody can say which place it has. */
export function scoreView(state, team) {
  const isHidden = state.hidden.scoreboard;
  const rows = state.teams
    .filter((one) => !isHidden || Object.hasOwn(state.scores, one.id))
    .map((one) => ({ ...one, score: state.scores[one.id] ?? 0 }))
    .sort((one, other) => other.score - one.score);
  rows.forEach((row, index) => { row.place = index + 1; });
  const note = rows.length
    ? 'Staff have hidden the scoreboard. You see your own team.'
    : 'Staff have hidden the scoreboard.';

  return html`
    ${isHidden && html`<p class="panel__body prose">${note}</p>`}
    ${(rows.length > 0 || !isHidden) && table({
      label: 'Score',
      rows,
      empty: 'No teams are in this game.',
      stack: false,
      headless: true,
      rowClass: (row) => row.id === team?.id && 'is-mine',
      columns: [
        ...(isHidden ? [] : [{ head: 'place', class: 'short', cell: (row) => row.place }]),
        { head: 'team', cell: (row) => html`${teamName(row)}${row.id === team?.id && html` <span class="weak">you</span>`}` },
        { head: 'score', class: 'num', cell: (row) => row.score.toFixed(1) },
      ],
    })}`;
}


/* Claiming ================================================================ */

const isWindowsPath = (path) => /^[a-z]:|\\/i.test(path);

/* The path as the shell of the host has to get it */
function quoted(path) {
  if (isWindowsPath(path)) return /[^\w:\\.-]/.test(path) ? `"${path}"` : path;
  return /[^\w/.-]/.test(path) ? `'${path.replaceAll("'", "'\\''")}'` : path;
}

function fileCommand(path) {
  return isWindowsPath(path)
    ? { before: 'echo ', after: ` > ${quoted(path)}` }
    : { before: "echo '", after: `' > ${quoted(path)}` };
}

/* One way per file: hosts with the same path share it. The usual files are there
 * if a host has them, and always while there are hosts that the viewer cannot see,
 * or none yet. Any other file is named after its hosts. */
function fileCommands({ boxes, hidden }) {
  const pathOf = (box) => box.claim_path ?? USUAL_CLAIM_FILES.linux;
  const paths = new Set(boxes.map(pathOf));
  const usual = Object.entries(USUAL_CLAIM_FILES)
    .filter(([, path]) => hidden.network_map || !boxes.length || paths.has(path))
    .map(([system, path]) => ({ path, label: `file on ${system}` }));
  const own = [...paths].filter((path) => !usual.some((one) => one.path === path)).map((path) => ({
    path,
    label: `file on ${boxes.filter((box) => pathOf(box) === path).map((box) => box.name).join(', ')}`,
  }));
  return [...usual, ...own].map(({ path, label }) => ({ way: `file ${path}`, label, ...fileCommand(path) }));
}

function listenerCommands(port) {
  return [
    {
      way: 'listener linux',
      label: 'listener on linux',
      before: "while :; do echo '",
      after: `' | nc -lN -p ${port}; done &`,
    },
    {
      way: 'listener windows',
      label: 'listener on windows',
      before: `powershell -c "$l=[Net.Sockets.TcpListener]${port};$l.Start();`
        + 'while($true){$c=$l.AcceptTcpClient();$w=New-Object IO.StreamWriter($c.GetStream());$w.WriteLine(\'',
      after: '\');$w.Flush();$c.Close()}"',
    },
  ];
}

/** Every way to claim a host in this game: `way` tells it apart from the others,
 * `label` is for people, and the command is the text before and after the token. */
export function claimCommands(state) {
  const { claim_mode: mode, claim_port: port } = state.game;
  return [
    ...(mode === 'file' ? [] : listenerCommands(port)),
    ...(mode === 'beacon' ? [] : fileCommands(state)),
  ];
}

function claimHint({ claim_mode: mode, scan_interval_sec: seconds }) {
  /* What the portal reads, see _poll_claims() in app/koth_scorer.py */
  const every = `Checked every ${seconds} ${seconds === 1 ? 'second' : 'seconds'}.`;
  if (mode === 'beacon') return `${every} Keep the listener running: while it is silent, another team can take the host.`;
  if (mode === 'both') return `${every} You need only one of them. A running listener counts before the file.`;
  return `${every} The latest write wins.`;
}

/** The token of the own team. It is only in the markup after "show". */
export function tokenView(team, { isShown = false } = {}) {
  const word = isShown ? 'hide' : 'show';
  return html`
    <p class="label">your token</p>
    <div class="command command--block">
      <code>${isShown ? team.submission_token : html`<span class="weak">hidden</span>`}</code>
      <div class="actions">
        <button class="button button--inline" type="button" data-action="show-token" aria-label="${word} your token">${word}</button>
        <button class="button button--inline" type="button" data-action="copy-token" aria-label="copy your token">copy</button>
      </div>
    </div>`;
}

/** How to claim a host: a choice of the ways, and the command of the chosen one.
 * `way` is what the player has chosen; if this game does not have it, the first
 * one counts. The token is not in the markup; the page copies it in. */
export function claimView(state, way) {
  const commands = claimCommands(state);
  const chosen = commands.find((one) => one.way === way) ?? commands[0];
  return html`
    <div class="claim-title">
      <h3 class="label" id="claim-title">claim a host</h3>
      <p class="hint weak">Run this on the host itself; the copy has your token in it.</p>
    </div>
    <div class="choice claim-ways" role="radiogroup" aria-labelledby="claim-title">${commands.map((one) => html`
      <label class="choice__option" data-key="${one.way}"><input type="radio" name="claim-way" value="${one.way}" ${one === chosen && 'checked'}>${one.label}</label>`)}
    </div>
    <div class="claim-commands">${commands.map((one) => html`
      <div class="command command--block ${one === chosen && 'is-chosen'}" data-key="${one.way}">
        <code>${one.before}<span class="weak">your-token</span>${one.after}</code>
        <button class="button button--inline" type="button" data-action="copy-claim" data-way="${one.way}" aria-label="copy the command: ${one.label}">copy</button>
      </div>`)}
    </div>
    <p class="hint weak">${claimHint(state.game)}</p>`;
}


/* Flags =================================================================== */

/** The answer to a submitted flag, as [sentence, ok | warn | bad]. */
export function flagResult(answer) {
  if (answer.accepted) return [`Accepted: ${answer.flag_name}, +${answer.points}.`, 'ok'];
  if (answer.reason === 'duplicate') return ['Your team has already submitted this flag.', 'warn'];
  return ['This is not a flag of this game.', 'bad'];
}


/* Events ================================================================== */

/** What a claim or flag event of the stream says, as { team, text }. `state`
 * only gives the team its name. It cannot say who held the host before: on a
 * slow connection it may be newer than the event. */
export function eventText(kind, event, state) {
  const team = state?.teams.find((one) => one.id === event.team_id)
    ?? { color: event.team_color, display_name: event.team_color };
  if (kind === 'flag') return { team, text: `submitted ${event.flag_name}, +${event.points}` };
  return { team, text: `took ${event.box_name}` };
}

/** One line of the log. Without a team it is about the game itself. */
export function eventLine({ time, team, text }) {
  return html`<time>${time}</time>${team ? teamName(team) : html`<span class="weak">game</span>`}<span>${text}</span>`;
}
