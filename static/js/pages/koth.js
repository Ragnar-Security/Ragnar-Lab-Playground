/* Page /koth: the running game. The markup comes from views/koth.js.
 *
 * The portal sends the whole state after every check of the hosts, and claims
 * and flags as they happen, over one stream. Only when the stream fails does
 * the page ask by itself. What it shows is exactly what the portal sends to
 * this viewer; nothing is hidden here. */

import { get, post } from '../core/api.js';
import { html } from '../core/dom.js';
import { patch } from '../core/patch.js';
import { copyText, countdown } from '../core/ui.js';
import {
  claimCommands, claimView, eventLine, eventText, flagResult, hostsView, scoreView, teamName,
} from '../views/koth.js';

/* After this many errors in a row, the page asks by itself. */
const ERRORS_BEFORE_ASKING = 3;
const ASK_EVERY_MS = 20_000;
/* The last minutes of a game are marked. */
const SOON_SECONDS = 5 * 60;
const MAX_EVENTS = 40;

const part = (name) => document.getElementById(name);
const gamePlace = part('koth');
const nonePlace = part('koth-none');
const connectionPlace = part('koth-connection');
const clockPlace = part('koth-clock');
const claimPlace = part('koth-claim');
const eventList = part('koth-events');
const flagForm = part('koth-flag-form');
const flagResultPlace = part('koth-flag-result');

let state = null;          // the last answer of the portal
let team;                  // the viewer's own team with its token, null without one, undefined until known
let isOver = false;        // the game on the page has ended
let isTokenShown = false;


/* Showing ================================================================= */

function showClock() {
  const { ends_at: endsAt } = state.game;
  /* Not rounded, or the clock would jump with every new state. */
  const left = endsAt && Math.max(0, (Date.parse(endsAt) - Date.now()) / 1000);
  let text = html`<span class="soft">no time limit</span>`;
  if (isOver) text = html`game over`;
  else if (endsAt) {
    text = html`<span class="visually-hidden">Time left</span> ${countdown(left)}${
      left <= SOON_SECONDS && html` <span class="warn">ends soon</span>`}`;
  }
  patch(clockPlace, text);
}

function showTeam() {
  part('koth-watching').hidden = team !== null;
  part('koth-team').hidden = !team || isOver;
  patch(part('koth-team-name'), team ? teamName(team) : html``);
  patch(claimPlace, team ? claimView(state, team, { isTokenShown }) : html``);
}

function show() {
  gamePlace.hidden = false;
  nonePlace.hidden = true;
  part('koth-name').textContent = state.game.name;
  part('koth-round').textContent = `round ${state.game.scoring_iteration}`;
  showClock();
  patch(part('koth-hosts'), hostsView(state, { team, access: gamePlace.dataset.access }));
  patch(part('koth-score'), scoreView(state, team));
  showTeam();
}

function showConnection(word, kind) {
  connectionPlace.textContent = word;
  connectionPlace.className = kind;
}

/* The newest event stands at the top. Lines are added one by one, so that a
 * screen reader reads only the new one. */
function addEvent(event) {
  const line = document.createElement('li');
  line.className = 'log__line';
  patch(line, eventLine({ time: new Date().toLocaleTimeString('en-GB'), ...event }));
  eventList.prepend(line);
  while (eventList.children.length > MAX_EVENTS) eventList.lastElementChild.remove();
  part('koth-quiet').hidden = true;
}

function endGame() {
  if (isOver || !state) return;
  isOver = true;
  addEvent({ text: 'the game has ended' });
  show();
}


/* Loading ================================================================= */

async function loadTeam() {
  ({ team } = await get('/koth/api/my-team'));
  if (state) show();
}

/* A new state from the stream or from a request. */
function apply(next) {
  if (next.game.id !== state?.game.id) {
    isOver = false;
    team = undefined;
    isTokenShown = false;
  }
  state = next;
  if (team === undefined) loadTeam().catch(() => { /* Asked again with the next state */ });
  show();
}

async function loadState() {
  const next = await get('/koth/api/state');
  if (next) {
    apply(next);
  } else if (state) {
    endGame();
  } else {
    patch(nonePlace, html`<section class="panel"><p class="panel__body prose">No game is running. This page shows the next one as soon as it starts.</p></section>`);
  }
}

async function start() {
  try {
    await loadState();
  } catch (error) {
    if (!state) patch(nonePlace, html`<p class="prose bad">${error.message}</p>`);
  }
  openStream();
}


/* Stream ================================================================== */

let stream = null;
let errors = 0;
let asking = null;   // timer, while the page asks by itself

function stopAsking() {
  clearInterval(asking);
  asking = null;
}

function startAsking() {
  if (asking !== null) return;
  const ask = () => { loadState().catch(() => { /* The next one may work. */ }); };
  /* What is on the page is old already, so the first question goes out now. */
  ask();
  asking = setInterval(ask, ASK_EVERY_MS);
}

function closeStream() {
  stopAsking();
  stream?.close();
  stream = null;
}

function openStream() {
  closeStream();
  errors = 0;
  stream = new EventSource('/koth/api/stream');

  stream.addEventListener('open', () => {
    errors = 0;
    stopAsking();
    showConnection('live', 'ok');
  });
  stream.addEventListener('error', () => {
    showConnection('reconnecting', 'warn');
    errors += 1;
    /* The browser gives up at once, without a second try, when the answer is
     * not a stream: the session is over, or a proxy answers while the portal
     * restarts. Nobody would notice that the page has stopped. */
    if (stream.readyState === EventSource.CLOSED || errors >= ERRORS_BEFORE_ASKING) startAsking();
  });

  stream.addEventListener('scan', (event) => apply(JSON.parse(event.data)));
  for (const kind of ['claim', 'flag']) {
    stream.addEventListener(kind, (event) => addEvent(eventText(kind, JSON.parse(event.data), state)));
  }
  stream.addEventListener('game_ended', endGame);
}

/* The portal keeps a stream open until the page closes it. pagehide also comes
 * when the browser puts the page aside for the Back button; pageshow brings it
 * back with what is true now. */
window.addEventListener('pagehide', closeStream);
window.addEventListener('pageshow', (event) => {
  if (event.persisted && !stream) start();
});

/* Staff may have moved the viewer to another team or made a new token. */
document.addEventListener('visibilitychange', () => {
  if (!document.hidden && state) loadTeam().catch(() => { /* Keep what is there. */ });
});


/* What a player does ====================================================== */

const ACTIONS = {
  'show-token': () => {
    isTokenShown = !isTokenShown;
    showTeam();
  },
  'copy-token': (button) => copyText(team.submission_token, button),
  'copy-claim': (button) => {
    const { before, after } = claimCommands(state)[button.dataset.index];
    copyText(before + team.submission_token + after, button);
  },
};

claimPlace.addEventListener('click', (event) => {
  const button = event.target.closest('[data-action]');
  if (button) ACTIONS[button.dataset.action](button);
});

flagForm.addEventListener('submit', async (event) => {
  event.preventDefault();
  const button = flagForm.querySelector('button');
  const value = flagForm.elements.value.value.trim();
  if (!value || button.disabled) return;

  button.disabled = true;
  flagResultPlace.textContent = '';
  let result;
  try {
    const answer = await post('/koth/api/flags/submit', { value });
    result = flagResult(answer);
    if (answer.accepted) flagForm.reset();
  } catch (error) {
    result = error.lost
      ? ['The portal did not answer. Submit the flag again: it counts only once.', 'warn']
      : [error.message, 'bad'];
  }
  button.disabled = false;
  [flagResultPlace.textContent] = result;
  flagResultPlace.className = `hint ${result[1]}`;
});

start();
