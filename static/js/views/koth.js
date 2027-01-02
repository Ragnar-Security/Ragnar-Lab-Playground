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
  let note = null;
  if (isHidden && !team) note = 'Staff have hidden the hosts.';
  else if (isHidden && !state.boxes.length) note = 'Staff have hidden the hosts. A host appears here when your team holds it.';
  else if (isHidden) note = 'Staff have hidden the hosts. You see the ones your team holds.';
  if (state.game.status !== 'active') {
    note = `The hosts are being set up again. ${note ?? 'The game goes on when they are ready.'}`;
  }
  return html`
    ${note && html`<p class="panel__body prose">${note}</p>`}
    ${(!isHidden || state.boxes.length > 0) && mapView(state, access)}`;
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

/* One row per file: hosts with the same path share it. While there are hosts
 * that the viewer cannot see, the usual files come first. */
function fileCommands({ boxes, hidden }) {
  const labels = new Map();
  if (hidden.network_map) {
    labels.set(USUAL_CLAIM_FILES.linux, 'a file, usually on linux');
    labels.set(USUAL_CLAIM_FILES.windows, 'a file, usually on windows');
  }
  const pathOf = (box) => box.claim_path ?? USUAL_CLAIM_FILES.linux;
  for (const path of new Set(boxes.map(pathOf))) {
    const hosts = boxes.filter((box) => pathOf(box) === path).map((box) => box.name);
    const isEverywhere = !hidden.network_map && hosts.length === boxes.length;
    if (!labels.has(path)) labels.set(path, `a file, on ${isEverywhere ? 'every host' : hosts.join(', ')}`);
  }
  return [...labels].map(([path, label]) => ({ label, ...fileCommand(path) }));
}

function listenerCommands(port) {
  return [
    { label: 'a listener, on linux', before: "while :; do echo '", after: `' | nc -lN -p ${port}; done &` },
    {
      label: 'a listener, on windows',
      before: `powershell -c "$l=[Net.Sockets.TcpListener]${port};$l.Start();`
        + 'while($true){$c=$l.AcceptTcpClient();$w=New-Object IO.StreamWriter($c.GetStream());$w.WriteLine(\'',
      after: '\');$w.Flush();$c.Close()}"',
    },
  ];
}

/** Every command that claims a host in this game: what it is for, and its text
 * before and after the token. */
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

/** What a player does: the token, and the commands that claim a host. The token
 * itself is only in the markup after "show"; the page copies it in. */
export function claimView(state, team, { isTokenShown = false } = {}) {
  return html`
    <p class="label">your token</p>
    <div class="command command--block">
      <code>${isTokenShown ? team.submission_token : html`<span class="weak">hidden</span>`}</code>
      <div class="actions">
        <button class="button button--inline" type="button" data-action="show-token" aria-label="${isTokenShown ? 'hide' : 'show'} your token">${isTokenShown ? 'hide' : 'show'}</button>
        <button class="button button--inline" type="button" data-action="copy-token" aria-label="copy your token">copy</button>
      </div>
    </div>
    <h3 class="panel__section">Claim a host</h3>
    <p class="hint weak">Run one of these on the host itself. The copy has your token in it.</p>
    ${claimCommands(state).map(({ label, before, after }, index) => html`
      <p class="label">${label}</p>
      <div class="command command--block claim">
        <code>${before}<span class="weak">your-token</span>${after}</code>
        <button class="button button--inline" type="button" data-action="copy-claim" data-index="${index}" aria-label="copy the command: ${label}">copy</button>
      </div>`)}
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

/** What a claim or flag event of the stream says, as { team, text }. `state` is
 * the state before the event: it still knows who held the host until now. */
export function eventText(kind, event, state) {
  const team = state?.teams.find((one) => one.id === event.team_id)
    ?? { color: event.team_color, display_name: event.team_color };
  if (kind === 'flag') return { team, text: `submitted ${event.flag_name}, +${event.points}` };
  const holder = state?.boxes.find((box) => box.id === event.box_id)?.owner_team_id;
  const before = holder !== event.team_id && state?.teams.find((one) => one.id === holder);
  return { team, text: `took ${event.box_name}${before ? ` from ${before.display_name}` : ''}` };
}

/** One line of the log. Without a team it is about the game itself. */
export function eventLine({ time, team, text }) {
  return html`<time>${time}</time>${team ? teamName(team) : html`<span class="weak">game</span>`}<span>${text}</span>`;
}
