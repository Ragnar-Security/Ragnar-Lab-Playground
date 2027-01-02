/* Page /koth: the running game. The markup comes from views/koth.js.
 *
 * The portal sends the whole state after every check of the hosts, and claims
 * and flags as they happen, over one stream. Each time the stream opens, and
 * while it is broken, the page asks for everything by itself. What is on the
 * page stays while the portal does not answer, with the time it is from. It is
 * exactly what the portal sends to this viewer; nothing is hidden here. */

import { get, post } from '../core/api.js';
import { clockTime, kindOf, listUnderCheck, noAnswer } from '../core/connection.js';
import { html } from '../core/dom.js';
import { patch } from '../core/patch.js';
import { colorOf, copyText, countdown, noticeView } from '../core/ui.js';
import {
  claimCommands, claimView, eventLine, eventText, flagResult, hostsView, scoreView, teamName, tokenView,
} from '../views/koth.js';

/* After this many errors in a row, the page asks by itself. */
const ERRORS_BEFORE_ASKING = 3;
const ASK_EVERY_MS = 20_000;
/* Shorter than that, or the next question would come before this one fails. */
const ANSWER_MS = 10_000;
/* The portal sends at least a ping every 15 seconds. After three of them are
 * missing, a stream only looks open, for example behind a dead network. */
const SILENCE_MS = 45_000;
/* The last minutes of a game are marked. */
const SOON_SECONDS = 5 * 60;
const MAX_EVENTS = 40;

const part = (name) => document.getElementById(name);
const gamePlace = part('koth');
const nonePlace = part('koth-none');
const connectionPlace = part('koth-connection');
const clockPlace = part('koth-clock');
const claimPlace = part('koth-claim');
const tokenPlace = part('koth-token');
const eventList = part('koth-events');
const flagForm = part('koth-flag-form');
const flagResultPlace = part('koth-flag-result');

let state = null;          // the last state of the portal
let team;                  // the viewer's own team with its token, null without one, undefined until known
let isOver = false;        // the game on the page has ended
let isTokenShown = false;

/* How this person claims hosts, for example "file /koth/claim". The browser
 * remembers it. Where it may not, because storage is blocked, the choice lasts as
 * long as the page. */
const CLAIM_WAY = 'koth-claim-way';
let claimWay = null;
try {
  claimWay = localStorage.getItem(CLAIM_WAY);
} catch { /* Blocked: the first way is shown. */ }

let isFlagUnsent = false;  // the flag in the field was not sent: this device was offline

let isLive = false;        // the stream has just sent something
let seenAt = null;         // when the portal has last sent something, as a Date
let problem = null;        // the error, if the last question got no answer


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
  patch(tokenPlace, canPlay ? tokenView(team, { isShown: isTokenShown }) : html``);
  patch(claimPlace, canPlay ? claimView(state, claimWay) : html``);
  /* Once somebody has chosen, the browser no longer follows the markup. */
  for (const radio of claimPlace.querySelectorAll('input')) radio.checked = radio.hasAttribute('checked');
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

/* The word beside the name of the game, and the line above it that says what is
 * wrong while questions get no answer. */
function showConnection() {
  const isGood = isLive && !problem?.lost;
  connectionPlace.textContent = isGood ? 'live' : `reconnecting${seenAt ? `, last seen ${clockTime(seenAt)}` : ''}`;
  connectionPlace.className = isGood ? 'ok' : 'warn';
  patch(part('koth-problem'), problem
    ? noticeView(problem.lost ? listUnderCheck(seenAt) : problem.message, kindOf(problem)) : html``);
}

function showFlagResult(text, kind) {
  flagResultPlace.textContent = text;
  flagResultPlace.className = `hint ${colorOf(kind)}`;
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
  isFlagUnsent = false;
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

/* The portal has said how the game stands. */
function heard() {
  seenAt = new Date();
  problem = null;
  showConnection();
}

/* Asks for the game and for the own team, and shows both. */
async function sync() {
  questions += 1;
  const question = questions;
  const newsBefore = news;
  try {
    const limits = { timeout: ANSWER_MS };
    const [next, own] = await Promise.all([get('/koth/api/state', limits), get('/koth/api/my-team', limits)]);
    if (question !== questions) return;
    heard();
    if (isLive) stopAsking();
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
    problem = error;
    showConnection();
    if (!state) {
      patch(nonePlace, html``);
    } else if ([401, 403].includes(error.status)) {
      forgetTeam(undefined);
      showTeam();
    }
    /* Otherwise the page keeps what it has; the next question may work. */
    keepAsking();
  }
}


/* Stream ================================================================== */

let stream = null;
let errors = 0;
let asking = null;   // timer, while the page asks by itself
let silence = null;  // timer that ends a stream without any event

function stopAsking() {
  clearInterval(asking);
  asking = null;
}

function keepAsking() {
  if (!stream) return;   // the page is closed, or put aside
  asking ??= setInterval(() => {
    sync();
    /* The browser does not try again by itself after it has given up. */
    if (stream.readyState === EventSource.CLOSED) openStream();
  }, ASK_EVERY_MS);
}

function startAsking() {
  if (asking !== null) return;
  /* What is on the page is old already, so the first question goes out now. */
  sync();
  keepAsking();
}

function waitForEvent() {
  clearTimeout(silence);
  silence = setTimeout(() => {
    isLive = false;
    showConnection();
    openStream();
    keepAsking();
  }, SILENCE_MS);
}

/* Any event proves that the stream works; that it is open does not. */
function proveStream() {
  isLive = true;
  /* With no news, what is on the page is still true. */
  if (!problem) seenAt = new Date();
  showConnection();
  waitForEvent();
}

function closeStream() {
  stopAsking();
  clearTimeout(silence);
  stream?.close();
  stream = null;
}

function openStream() {
  stream?.close();
  errors = 0;
  stream = new EventSource('/koth/api/stream');
  waitForEvent();
  for (const kind of ['ping', 'scan', 'claim', 'flag', 'team', 'game_ended']) {
    stream.addEventListener(kind, proveStream);
  }

  /* Also after a break: nobody knows what the page has missed, and a stream
   * says nothing about a game that has ended meanwhile. */
  stream.addEventListener('open', () => {
    errors = 0;
    sync();
  });
  stream.addEventListener('error', () => {
    isLive = false;
    showConnection();
    errors += 1;
    /* The browser gives up at once, without a second try, when the answer is
     * not a stream: the session is over, or a proxy answers while the portal
     * restarts. Nobody would notice that the page has stopped. */
    if (!state || stream.readyState === EventSource.CLOSED || errors >= ERRORS_BEFORE_ASKING) startAsking();
  });

  stream.addEventListener('scan', (event) => {
    news += 1;
    heard();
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
    heard();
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

/* A stream can look open for minutes after the device has lost its network, so
 * the page asks at once, and takes a new stream when the network is back. */
window.addEventListener('offline', () => {
  if (!stream) return;
  isLive = false;
  sync();
  /* This answer may still arrive, just before the network is gone. */
  keepAsking();
});
window.addEventListener('online', () => {
  if (isFlagUnsent) {
    isFlagUnsent = false;
    showFlagResult('This device is online again. The flag was not submitted, so submit it now.', 'ok');
  }
  if (stream) openStream();
});


/* What a player does ====================================================== */

const ACTIONS = {
  'show-token': () => {
    isTokenShown = !isTokenShown;
    showTeam();
  },
  'copy-token': (button) => copyText(team.submission_token, button),
  'copy-claim': (button) => {
    const { before, after } = claimCommands(state).find((one) => one.way === button.dataset.way);
    copyText(before + team.submission_token + after, button);
  },
};

part('koth-team').addEventListener('click', (event) => {
  const button = event.target.closest('[data-action]');
  if (button) ACTIONS[button.dataset.action](button);
});

claimPlace.addEventListener('change', (event) => {
  claimWay = event.target.value;
  try {
    localStorage.setItem(CLAIM_WAY, claimWay);
  } catch { /* Blocked: this page still knows. */ }
  showTeam();
});

flagForm.addEventListener('submit', async (event) => {
  event.preventDefault();
  const button = flagForm.querySelector('button');
  const value = flagForm.elements.value.value.trim();
  if (!value || button.disabled) return;

  button.disabled = true;
  flagResultPlace.textContent = '';
  isFlagUnsent = false;
  let text;
  let kind;
  try {
    const answer = await post('/koth/api/flags/submit', { value });
    [text, kind] = flagResult(answer);
    if (answer.accepted) flagForm.reset();
  } catch (error) {
    text = error.message;
    kind = kindOf(error);
    if (error.lost) text = `${noAnswer()} Your flag may have arrived. Submit it again: it counts only once.`;
    if (error.unsent) {
      isFlagUnsent = true;
      text = 'This device is offline, so the flag was not submitted. It stays in the field.';
    }
  }
  button.disabled = false;
  showFlagResult(text, kind);
});

openStream();
