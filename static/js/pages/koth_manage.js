/* Page /admin/koth: create, run and end a game. The markup comes from
 * views/koth_manage.js.
 *
 * After every change the page loads the game again, whatever the answer was, so
 * it shows what is true and not what was pressed. What is on the page stays
 * while the portal does not answer, with the time it is from.
 *
 * Somebody else may end this game and start another one while a question is
 * open here. So every function that asks takes the game it was pressed for, and
 * its request and every look at the result name that game and no other. */

import { del, get, patch as change, post } from '../core/api.js';
import { clockTime, kindOf, listUnderCheck, noAnswer } from '../core/connection.js';
import { formDialog, openDialog } from '../core/dialog.js';
import { html } from '../core/dom.js';
import { focusTitle, patch } from '../core/patch.js';
import { copyText, notice, noticeView } from '../core/ui.js';
import {
  flagChanges, flagFields, flagsView, gameView, newGame, newGameView, scoringChanges, scoringView,
  teamsView, uploadView,
} from '../views/koth_manage.js';
import { loadError } from '../views/load_error.js';

/* A deploy is watched closely. Otherwise this catches what happens without this
 * page: the time runs out, or somebody else changes something. */
const WATCH_MS = 3000;
const REFRESH_MS = 30_000;

const part = (name) => document.getElementById(name);
const gamePlace = part('game');
const loadingPlace = part('game-loading');
const newGamePlace = part('new-game');
const scoringForm = document.querySelector('[data-form="scoring"]');
const newGameForm = document.querySelector('[data-form="new-game"]');

let data = null;          // the last answer: { game, teams, flags, boxes, ... }, or { game: null }
let seenAt = null;        // when it came, as a Date
let problem = null;       // the error, if the last question got no answer
let busy = null;          // { id, word } of the game whose long request is running
let question = null;      // the dialog that is open about the game on the page
let loads = 0;            // only the answer to the latest question counts
let timer = null;
let isUnsent = false;     // the last change was not sent, because this device was offline
const shownFlags = new Set();
const shownTokens = new Set();

const urlOf = (game, rest = '') => `/koth/api/games/${game.id}${rest}`;
const currentGame = () => get('/koth/api/games/current');


/* Showing ================================================================= */

function show() {
  const hasGame = data.game !== null;
  loadingPlace.hidden = true;
  gamePlace.hidden = !hasGame;
  newGamePlace.hidden = hasGame;
  if (!hasGame) return;

  const { game, teams, flags, boxes } = data;
  const secondsLeft = game.ends_at && Math.max(0, (Date.parse(game.ends_at) - Date.now()) / 1000);
  const word = busy?.id === game.id ? busy.word : null;
  const lastSeen = problem?.lost ? clockTime(seenAt) : null;
  patch(part('game-panel'), gameView(data, { secondsLeft, busy: word, lastSeen }));
  /* A switch shows what the portal has stored, also after a refusal. */
  for (const field of gamePlace.querySelectorAll('[data-setting]')) {
    field.checked = game[field.dataset.setting];
  }
  part('scoring').hidden = game.status === 'deploying';
  patch(scoringForm, scoringView(game, { busy: word }));
  patch(part('flags'), flagsView(flags, [...shownFlags]));
  patch(part('teams'), teamsView(teams, [...shownTokens]));
}

/* Keeps an answer. If the game on the page is not in it any more, everything
 * about it goes: its flags and tokens, and a question that is open about it. */
function keep(answer) {
  const before = data?.game;
  data = answer;
  if (!before || before.id === answer?.game?.id) return;
  shownFlags.clear();
  shownTokens.clear();
  gamePlace.hidden = true;
  for (const name of ['game-panel', 'flags', 'teams']) patch(part(name), html``);
  /* A request that is under way finishes: it names its own game. */
  const isSending = question?.element.querySelector('form')?.getAttribute('aria-busy') === 'true';
  if (question && !isSending) {
    question.element.close();
    /* The button that has opened it is gone. */
    focusTitle();
    notice(`${before.name} is no longer the current game, so nothing was sent.`, 'warn');
  }
}

/* Above what is on the page; without that, the error stands in its place. */
function showProblem() {
  patch(part('game-problem'), problem && loadingPlace.hidden
    ? noticeView(problem.lost ? listUnderCheck(seenAt) : problem.message, kindOf(problem)) : html``);
}

/* The labs and the groups are only needed when there is no game. */
async function showNewGameForm() {
  const [{ deployment_groups: labs }, { groups }] = await Promise.all([get('/templates'), get('/admin/groups')]);
  patch(newGameForm, newGameView(labs.filter((lab) => lab.koth_mode), groups));
  newGameForm.reset();
}

async function load() {
  loads += 1;
  const ticket = loads;
  clearTimeout(timer);
  try {
    const answer = await currentGame();
    if (ticket !== loads) return;
    seenAt = new Date();
    problem = null;
    /* A game that is ending is gone at once, but its hosts take minutes. */
    if (answer.game || !busy) keep(answer);
    if (!data.game && newGamePlace.hidden) {
      await showNewGameForm();
      if (ticket !== loads) return;
    }
    show();
  } catch (error) {
    if (ticket !== loads) return;
    problem = error;
    if ([401, 403].includes(error.status)) {
      keep(null);
      newGamePlace.hidden = true;
    }
    if (data?.game) {
      show();
    } else if (newGamePlace.hidden) {
      loadingPlace.hidden = false;
      patch(loadingPlace, html`<section class="panel">${loadError(error.message, kindOf(error))}</section>`);
    }
  }
  showProblem();
  const isWatching = busy || (data?.game?.status === 'deploying' && data.deploy_is_alive);
  timer = setTimeout(load, isWatching ? WATCH_MS : REFRESH_MS);
}


/* Requests ================================================================ */

/* Sends a change and says how it ended. `slow` is the { id, word } of one that
 * takes minutes: the page shows the word, and goes on watching the game. */
async function send(request, { done, slow = null }) {
  busy = slow;
  isUnsent = false;
  if (slow) {
    show();
    clearTimeout(timer);
    timer = setTimeout(load, WATCH_MS);
  }
  let text;
  let kind = 'ok';
  try {
    const answer = await request();
    text = typeof done === 'function' ? done(answer) : done;
  } catch (error) {
    text = error.status === 404 ? 'This is no longer there. The page shows what is there now.' : error.message;
    kind = kindOf(error);
    isUnsent = error.unsent === true;
  }
  busy = null;
  await load();
  notice(text, kind);
  part('notice').scrollIntoView({ block: 'nearest' });
}

/* Opens a dialog about the game on the page; keep() closes it with that game.
 * Takes the options of openDialog(), and of formDialog() if that is `open`. */
async function ask(options, open = openDialog) {
  const answer = open({ ...options, setup: (dialog) => { question = dialog; } });
  const result = await answer;
  question = null;
  return result;
}

/* A yes or no. Resolves to true only for yes. */
async function confirmed({ text, ...options }) {
  return await ask({ ...options, body: html`<p class="prose">${text}</p>` }) !== null;
}

/* `game` as it is now, after an answer got lost, or null if there is another
 * one or none in its place. */
async function again(game) {
  const answer = await currentGame();
  return answer.game?.id === game.id ? answer : null;
}

/* After a lost answer: whether a flag like this is there now. null is "nobody
 * knows", see openDialog(). */
async function hasFlag(game, wanted, isOther) {
  const now = await again(game);
  return now && now.flags.some((flag) => isOther(flag)
    && ['name', 'value', 'points', 'box_id'].every((name) => flag[name] === wanted[name]));
}

/* Shows the game after a dialog has changed it. */
async function afterDialog(result, text) {
  if (!result) return;
  await load();
  if (result.lost) notice(`${noAnswer()} Look whether it was done before you try again.`, 'connection');
  else notice(text);
}


/* Game ==================================================================== */

async function deploy({ game }) {
  if (!await confirmed({
    title: 'Deploy this game?',
    text: `The machines of ${game.deployment_group_name} are created, and ${game.name} starts.`,
    action: 'Deploy',
  })) return;
  await send(() => post(urlOf(game, '/deploy')),
    { slow: { id: game.id, word: 'deploying' }, done: `${game.name} is running.` });
}

async function deleteDraft({ game }) {
  await afterDialog(await ask({
    title: 'Delete this draft?',
    body: html`<p class="prose">${game.name} is deleted with its flags and tokens. VLANs ${game.entry_vlan_tag} and ${game.internal_vlan_tag} are free again.</p>`,
    action: 'Delete',
    danger: true,
    send: () => del(urlOf(game)),
    check: async () => await again(game) === null,
  }), `${game.name} was deleted.`);
}

async function forceReset({ game }) {
  if (!await confirmed({
    title: 'Reset this game to a draft?',
    text: `Machines that were already created for ${game.name} are destroyed, and it can be deployed again. `
      + 'Teams, tokens, flags and scores stay. The portal refuses this while the deploy is still working.',
    action: 'Reset',
    danger: true,
  })) return;
  await send(() => post(urlOf(game, '/force-reset')), {
    slow: { id: game.id, word: 'resetting' },
    done: (answer) => `The game is a draft again. Machines destroyed: ${answer.destroyed_vms}.`,
  });
}

async function redeploy({ game, boxes }) {
  if (!await confirmed({
    title: 'Redeploy the hosts?',
    text: `All ${boxes.length} hosts of ${game.name} are destroyed and created again, and nobody holds one then. Scores, teams and tokens stay.`,
    action: 'Redeploy',
    danger: true,
  })) return;
  await send(() => post(urlOf(game, '/redeploy')),
    { slow: { id: game.id, word: 'deploying' }, done: 'The hosts are new.' });
}

async function endGame({ game, boxes }) {
  if (!await confirmed({
    title: 'End this game?',
    text: `All ${boxes.length} hosts of ${game.name} are destroyed, and the score stands. This cannot be undone.`,
    action: 'End game',
    danger: true,
  })) return;
  await send(() => post(urlOf(game, '/end')), {
    slow: { id: game.id, word: 'ending' },
    done: (answer) => `${game.name} has ended. Machines destroyed: ${answer.destroyed_vms}.`,
  });
}

function refreshAddresses({ game }) {
  return send(() => post(urlOf(game, '/refresh-ips')), {
    slow: { id: game.id, word: 'reading the addresses' },
    done: (answer) => `Hosts with a new address: ${answer.updated}.`,
  });
}


/* Flags =================================================================== */

async function addFlag({ game, flags, boxes }) {
  const before = new Set(flags.map((flag) => flag.id));
  await afterDialog(await ask({
    title: 'Add a flag',
    action: 'Add',
    fields: flagFields(boxes),
    send: (values) => post(urlOf(game, '/flags'), flagChanges(values)),
    check: (values) => hasFlag(game, flagChanges(values), (flag) => !before.has(flag.id)),
  }, formDialog), 'The flag was added.');
}

async function editFlag({ game, flags, boxes }, id) {
  const flag = flags.find((one) => one.id === id);
  await afterDialog(await ask({
    title: `Edit ${flag.name}`,
    action: 'Save',
    fields: flagFields(boxes, flag),
    send: (values) => change(urlOf(game, `/flags/${id}`), flagChanges(values)),
    check: (values) => hasFlag(game, flagChanges(values), (one) => one.id === id),
  }, formDialog), 'The flag was saved.');
}

async function removeFlag({ game, flags }, id) {
  const { name } = flags.find((flag) => flag.id === id);
  const isGone = async () => !(await again(game))?.flags.some((flag) => flag.id === id);
  let refusal = null;   // the portal's count of the teams that have scored it
  let result = await ask({
    title: 'Remove this flag?',
    body: html`<p class="prose">${name} can no longer be submitted.</p>`,
    action: 'Remove',
    danger: true,
    send: async () => {
      try {
        return await del(urlOf(game, `/flags/${id}`));
      } catch (error) {
        if (!error.body?.force_required) throw error;
        refusal = error.body;
        return null;
      }
    },
    check: isGone,
  });
  if (result && refusal) {
    const count = refusal.accepted_count;
    result = await ask({
      title: 'Take the points back too?',
      body: html`<p class="prose">${count === 1 ? '1 team has' : `${count} teams have`} already submitted ${name}. If you remove it, ${count === 1 ? 'it loses' : 'they lose'} its points.</p>`,
      action: 'Remove anyway',
      danger: true,
      send: () => del(urlOf(game, `/flags/${id}?force=1`)),
      check: isGone,
    });
  }
  await afterDialog(result, `${name} was removed.`);
}

async function uploadFlags({ game }) {
  const result = await ask({
    title: 'Upload flags',
    body: uploadView(),
    action: 'Upload',
    send: async (values) => post(urlOf(game, '/flags/upload'), { yaml: await values.file.text() }),
  });
  await afterDialog(result, `Flags added: ${result?.answer?.added}.`);
}


/* Teams =================================================================== */

async function rotateToken({ game, teams }, id) {
  const team = teams.find((one) => one.id === id);
  await afterDialog(await ask({
    title: 'Make a new token?',
    body: html`<p class="prose">The old token of ${team.display_name} stops working at once. The team has to claim with the new one, which its members see on their page.</p>`,
    action: 'New token',
    danger: true,
    send: () => post(urlOf(game, `/teams/${id}/rotate-token`)),
    check: async () => {
      const now = await again(game);
      return now && now.teams.find((one) => one.id === id).submission_token !== team.submission_token;
    },
  }), `${team.display_name} has a new token.`);
}


/* Events ================================================================== */

function toggle(shown, id) {
  if (!shown.delete(id)) shown.add(id);
  show();
}

/* Each gets what the page showed when the button was pressed: `data`, the id of
 * the row, and the button. */
const ACTIONS = {
  retry: load,
  deploy,
  delete: deleteDraft,
  'force-reset': forceReset,
  redeploy,
  end: endGame,
  'refresh-ips': refreshAddresses,
  'add-flag': addFlag,
  'edit-flag': editFlag,
  'remove-flag': removeFlag,
  'upload-flags': uploadFlags,
  'show-flag': (_, id) => toggle(shownFlags, id),
  'show-token': (_, id) => toggle(shownTokens, id),
  'copy-token': ({ teams }, id, button) => copyText(teams.find((team) => team.id === id).submission_token, button),
  'rotate-token': rotateToken,
};

const FORMS = {
  extend: ({ game }, values) => send(() => change(urlOf(game), { extend_minutes: Number(values.minutes) }),
    { done: `Minutes added: ${values.minutes}.` }),
  scoring: ({ game }, values) => send(() => change(urlOf(game), scoringChanges(values)), { done: 'The scoring was saved.' }),
  'new-game': (_, values, form) => {
    const teamIds = [...form.querySelectorAll('[name="team"]:checked')].map((box) => Number(box.value));
    return send(() => post('/koth/api/games', newGame(values, teamIds)),
      { done: (answer) => `${answer.game.name} is a draft now.` });
  },
};

const page = part('page');

page.addEventListener('click', (event) => {
  const button = event.target.closest('[data-action]');
  if (button) ACTIONS[button.dataset.action](data, Number(button.dataset.id), button);
});

page.addEventListener('submit', async (event) => {
  event.preventDefault();
  const form = event.target;
  const button = form.querySelector('button');
  if (button.disabled) return;
  button.disabled = true;
  await FORMS[form.dataset.form](data, Object.fromEntries(new FormData(form)), form);
  button.disabled = false;
});

page.addEventListener('change', (event) => {
  const { checked, dataset: { setting } } = event.target;
  const { game } = data ?? {};
  if (setting) send(() => change(urlOf(game), { [setting]: checked }), { done: 'Saved.' });
});

/* The answer, or that there is none, lets the page say at once how things are. */
window.addEventListener('offline', load);
window.addEventListener('online', () => {
  if (isUnsent) notice('This device is online again. Nothing was sent, so try again.');
  isUnsent = false;
  load();
});

load();
