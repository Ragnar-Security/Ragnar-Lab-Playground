/* Page /koth: the running game. The markup comes from views/koth.js.
 *
 * The portal sends the whole state after every check of the hosts, and claims
 * and flags as they happen, over one stream. Each time the stream opens, and
 * while it is broken, the page asks for everything by itself. What it shows is
 * exactly what the portal sends to this viewer; nothing is hidden here. */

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

let state = null;          // the last state of the portal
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
  const canPlay = Boolean(team) && !isOver;
  part('koth-watching').hidden = isOver || team !== null;
  part('koth-team').hidden = !canPlay;
  patch(part('koth-team-name'), team ? teamName(team) : html``);
  patch(claimPlace, canPlay ? claimView(state, team, { isTokenShown }) : html``);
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

/* Takes the token, and a flag somebody has typed, off the page. `next` is what
 * is known about the team from now on. */
function forgetTeam(next) {
  team = next;
  isTokenShown = false;
  flagForm.reset();
  flagResultPlace.textContent = '';
}

function endGame() {
  if (isOver || !state) return;
  isOver = true;
  /* The score still marks the own team. Its token is no longer needed. */
  forgetTeam(team && { ...team, submission_token: null });
  addEvent({ text: 'the game has ended' });
  show();
}

function applyState(next) {
  if (next.game.id !== state?.game.id) forgetTeam(undefined);
  state = next;
  isOver = false;
}


/* Asking ================================================================== */

let questions = 0;   // only the answer to the latest question counts
let news = 0;        // what the stream has sent: states, and the end of a game

/* Asks for the game and for the own team, and shows both. */
async function sync() {
  questions += 1;
  const question = questions;
  const newsBefore = news;
  try {
    const [next, own] = await Promise.all([get('/koth/api/state'), get('/koth/api/my-team')]);
    if (question !== questions) return;
    /* What the stream has sent meanwhile is newer than this answer. */
    if (newsBefore === news) {
      if (next) applyState(next);
      else endGame();
    }
    if (!state) {
      patch(nonePlace, html`<section class="panel"><p class="panel__body prose">No game is running. This page shows the next one as soon as it starts.</p></section>`);
      return;
    }
    if (!isOver) {
      if (own.team?.id !== team?.id) forgetTeam(own.team);
      team = own.team;
    }
    show();
  } catch (error) {
    if (question !== questions) return;
    if (!state) {
      patch(nonePlace, html`<p class="prose bad">${error.message}</p>`);
    } else if ([401, 403].includes(error.status)) {
      forgetTeam(undefined);
      showTeam();
    }
    /* Otherwise the page keeps what it has; the next question may work. */
  }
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
  /* What is on the page is old already, so the first question goes out now. */
  sync();
  asking = setInterval(sync, ASK_EVERY_MS);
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

  /* Also after a break: nobody knows what the page has missed, and a stream
   * says nothing about a game that has ended meanwhile. */
  stream.addEventListener('open', () => {
    errors = 0;
    stopAsking();
    showConnection('live', 'ok');
    sync();
  });
  stream.addEventListener('error', () => {
    showConnection('reconnecting', 'warn');
    errors += 1;
    /* The browser gives up at once, without a second try, when the answer is
     * not a stream: the session is over, or a proxy answers while the portal
     * restarts. Nobody would notice that the page has stopped. */
    if (!state || stream.readyState === EventSource.CLOSED || errors >= ERRORS_BEFORE_ASKING) startAsking();
  });

  stream.addEventListener('scan', (event) => {
    news += 1;
    const isStart = isOver;
    applyState(JSON.parse(event.data));
    show();
    if (isStart || team === undefined) sync();
  });
  for (const kind of ['claim', 'flag']) {
    stream.addEventListener(kind, (event) => addEvent(eventText(kind, JSON.parse(event.data), state)));
  }
  stream.addEventListener('game_ended', () => {
    news += 1;
    endGame();
  });
  /* The viewer is on another team now, on none, or their team has a new token. */
  stream.addEventListener('team', () => {
    forgetTeam(undefined);
    if (state) showTeam();
    sync();
  });
}

/* The portal keeps a stream open until the page closes it. pagehide also comes
 * when the browser puts the page aside for the Back button; pageshow brings it
 * back with what is true now. */
window.addEventListener('pagehide', closeStream);
window.addEventListener('pageshow', (event) => {
  if (event.persisted && !stream) openStream();
});

document.addEventListener('visibilitychange', () => {
  if (!document.hidden && stream) sync();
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

openStream();
