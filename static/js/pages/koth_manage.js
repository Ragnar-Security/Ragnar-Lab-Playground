/* Page /admin/koth: create, run and end a game. The markup comes from
 * views/koth_manage.js.
 *
 * After every change the page loads the game again, whatever the answer was, so
 * it shows what is true and not what was pressed. */

import { del, get, patch as change, post } from '../core/api.js';
import { confirmDialog, formDialog, openDialog } from '../core/dialog.js';
import { html } from '../core/dom.js';
import { patch } from '../core/patch.js';
import { copyText, notice } from '../core/ui.js';
import {
  flagChanges, flagFields, flagsView, gameView, newGame, newGameView, scoringChanges, scoringView,
  teamsView, uploadView,
} from '../views/koth_manage.js';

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

let data = null;          // the last answer: { game, teams, flags, boxes }, or { game: null }
let busy = null;          // word for the long request that is running
let loads = 0;            // only the answer to the latest question counts
let timer = null;
const shownFlags = new Set();
const shownTokens = new Set();

const gameUrl = (rest = '') => `/koth/api/games/${data.game.id}${rest}`;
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
  patch(part('game-panel'), gameView(data, { secondsLeft, busy }));
  /* A switch shows what the portal has stored, also after a refusal. */
  for (const field of gamePlace.querySelectorAll('[data-setting]')) {
    field.checked = game[field.dataset.setting];
  }
  part('scoring').hidden = game.status === 'deploying';
  patch(scoringForm, scoringView(game, { busy }));
  patch(part('flags'), flagsView(flags, [...shownFlags]));
  patch(part('teams'), teamsView(teams, [...shownTokens]));
}

/* The labs and the groups are only needed when there is no game. */
async function showNewGameForm() {
  const [{ deployment_groups: labs }, { groups }] = await Promise.all([get('/templates'), get('/admin/groups')]);
  patch(newGameForm, newGameView(labs.filter((lab) => lab.koth_mode), groups));
}

async function load() {
  loads += 1;
  const ticket = loads;
  clearTimeout(timer);
  try {
    const answer = await currentGame();
    if (ticket !== loads) return;
    /* A game that is ending is gone at once, but its hosts take minutes. */
    const isEnding = !answer.game && busy;
    if (!answer.game && !isEnding && newGamePlace.hidden) {
      await showNewGameForm();
      newGameForm.reset();
      if (ticket !== loads) return;
    }
    if (!isEnding) data = answer;
    show();
  } catch (error) {
    if (ticket !== loads) return;
    if (data) {
      if (!busy) notice(error.message, 'warn');
    } else {
      patch(loadingPlace, html`
        <p class="prose bad">${error.message}</p>
        <p class="panel__section"><button class="button" type="button" data-action="retry">Try again</button></p>`);
    }
  }
  const isWatching = busy || data?.game?.status === 'deploying';
  timer = setTimeout(load, isWatching ? WATCH_MS : REFRESH_MS);
}


/* Requests ================================================================ */

/* Sends a change and says how it ended. `word` is for one that takes minutes:
 * the page shows it, and goes on watching the game meanwhile. */
async function send(request, { done, word = null }) {
  busy = word;
  if (word) {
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
    text = error.message;
    kind = error.lost ? 'warn' : 'bad';
  }
  busy = null;
  await load();
  notice(text, kind);
  part('notice').scrollIntoView({ block: 'nearest' });
}

/* After a lost answer in a dialog: whether a flag like this is there now. */
async function hasFlag(wanted, isOther) {
  const { flags } = await currentGame();
  return flags.some((flag) => isOther(flag)
    && ['name', 'value', 'points', 'box_id'].every((name) => flag[name] === wanted[name]));
}

/* Shows the game after a dialog has changed it. */
async function afterDialog(result, text) {
  if (!result) return;
  await load();
  if (result.lost) notice('The portal did not answer. Look whether it was done before you try again.', 'warn');
  else notice(text);
}


/* Game ==================================================================== */

async function deploy() {
  const { name, deployment_group_name: lab } = data.game;
  if (!await confirmDialog({
    title: 'Deploy this game?', text: `The machines of ${lab} are created, and ${name} starts.`, action: 'Deploy',
  })) return;
  await send(() => post(gameUrl('/deploy')), { word: 'deploying', done: `${name} is running.` });
}

async function deleteDraft() {
  const { game } = data;
  await afterDialog(await openDialog({
    title: 'Delete this draft?',
    body: html`<p class="prose">${game.name} is deleted with its flags and tokens. VLANs ${game.entry_vlan_tag} and ${game.internal_vlan_tag} are free again.</p>`,
    action: 'Delete',
    danger: true,
    send: () => del(gameUrl()),
    check: async () => (await currentGame()).game?.id !== game.id,
  }), `${game.name} was deleted.`);
}

async function forceReset() {
  if (!await confirmDialog({
    title: 'Reset this game to a draft?',
    text: `Machines that were already created for ${data.game.name} are destroyed. The portal refuses this while the deploy is still working.`,
    action: 'Reset',
    danger: true,
  })) return;
  await send(() => post(gameUrl('/force-reset')), {
    word: 'resetting',
    done: (answer) => `The game is a draft again. Machines destroyed: ${answer.destroyed_vms}.`,
  });
}

async function redeploy() {
  if (!await confirmDialog({
    title: 'Redeploy the hosts?',
    text: `All ${data.boxes.length} hosts are destroyed and created again, and nobody holds one then. Scores, teams and tokens stay.`,
    action: 'Redeploy',
    danger: true,
  })) return;
  await send(() => post(gameUrl('/redeploy')), { word: 'deploying', done: 'The hosts are new.' });
}

async function endGame() {
  const { name } = data.game;
  if (!await confirmDialog({
    title: 'End this game?',
    text: `All ${data.boxes.length} hosts of ${name} are destroyed, and the score stands. This cannot be undone.`,
    action: 'End game',
    danger: true,
  })) return;
  await send(() => post(gameUrl('/end')), {
    word: 'ending',
    done: (answer) => `${name} has ended. Machines destroyed: ${answer.destroyed_vms}.`,
  });
}

function refreshAddresses() {
  return send(() => post(gameUrl('/refresh-ips')), {
    word: 'reading the addresses',
    done: (answer) => `Hosts with a new address: ${answer.updated}.`,
  });
}


/* Flags =================================================================== */

const flagById = (id) => data.flags.find((flag) => flag.id === id);

async function addFlag() {
  const before = new Set(data.flags.map((flag) => flag.id));
  await afterDialog(await formDialog({
    title: 'Add a flag',
    action: 'Add',
    fields: flagFields(data.boxes),
    send: (values) => post(gameUrl('/flags'), flagChanges(values)),
    check: (values) => hasFlag(flagChanges(values), (flag) => !before.has(flag.id)),
  }), 'The flag was added.');
}

async function editFlag(id) {
  const flag = flagById(id);
  await afterDialog(await formDialog({
    title: `Edit ${flag.name}`,
    action: 'Save',
    fields: flagFields(data.boxes, flag),
    send: (values) => change(gameUrl(`/flags/${id}`), flagChanges(values)),
    check: (values) => hasFlag(flagChanges(values), (one) => one.id === id),
  }), 'The flag was saved.');
}

async function removeFlag(id) {
  const { name } = flagById(id);
  const isGone = async () => !(await currentGame()).flags?.some((flag) => flag.id === id);
  let refusal = null;   // the portal's count of the teams that have scored it
  let result = await openDialog({
    title: 'Remove this flag?',
    body: html`<p class="prose">${name} can no longer be submitted.</p>`,
    action: 'Remove',
    danger: true,
    send: async () => {
      try {
        return await del(gameUrl(`/flags/${id}`));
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
    result = await openDialog({
      title: 'Take the points back too?',
      body: html`<p class="prose">${count === 1 ? '1 team has' : `${count} teams have`} already submitted ${name}. If you remove it, ${count === 1 ? 'it loses' : 'they lose'} its points.</p>`,
      action: 'Remove anyway',
      danger: true,
      send: () => del(gameUrl(`/flags/${id}?force=1`)),
      check: isGone,
    });
  }
  await afterDialog(result, `${name} was removed.`);
}

async function uploadFlags() {
  const result = await openDialog({
    title: 'Upload flags',
    body: uploadView(),
    action: 'Upload',
    send: async (values) => post(gameUrl('/flags/upload'), { yaml: await values.file.text() }),
  });
  await afterDialog(result, `Flags added: ${result?.answer?.added}.`);
}


/* Teams =================================================================== */

async function rotateToken(id) {
  const team = data.teams.find((one) => one.id === id);
  await afterDialog(await openDialog({
    title: 'Make a new token?',
    body: html`<p class="prose">The old token of ${team.display_name} stops working at once. The team has to claim with the new one, which its members see on their page.</p>`,
    action: 'New token',
    danger: true,
    send: () => post(gameUrl(`/teams/${id}/rotate-token`)),
    check: async () => (await currentGame()).teams?.find((one) => one.id === id)?.submission_token !== team.submission_token,
  }), `${team.display_name} has a new token.`);
}


/* Events ================================================================== */

function toggle(shown, id) {
  if (!shown.delete(id)) shown.add(id);
  show();
}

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
  'show-flag': (id) => toggle(shownFlags, id),
  'show-token': (id) => toggle(shownTokens, id),
  'copy-token': (id, button) => copyText(data.teams.find((team) => team.id === id).submission_token, button),
  'rotate-token': rotateToken,
};

const FORMS = {
  extend: (values) => send(() => change(gameUrl(), { extend_minutes: Number(values.minutes) }),
    { done: `Minutes added: ${values.minutes}.` }),
  scoring: (values) => send(() => change(gameUrl(), scoringChanges(values)), { done: 'The scoring was saved.' }),
  'new-game': (values, form) => {
    const teamIds = [...form.querySelectorAll('[name="team"]:checked')].map((box) => Number(box.value));
    return send(() => post('/koth/api/games', newGame(values, teamIds)),
      { done: (answer) => `${answer.game.name} is a draft now.` });
  },
};

const page = part('page');

page.addEventListener('click', (event) => {
  const button = event.target.closest('[data-action]');
  if (button) ACTIONS[button.dataset.action](Number(button.dataset.id), button);
});

page.addEventListener('submit', async (event) => {
  event.preventDefault();
  const form = event.target;
  const button = form.querySelector('button');
  if (button.disabled) return;
  button.disabled = true;
  await FORMS[form.dataset.form](Object.fromEntries(new FormData(form)), form);
  button.disabled = false;
});

page.addEventListener('change', (event) => {
  const { checked, dataset: { setting } } = event.target;
  if (setting) send(() => change(gameUrl(), { [setting]: checked }), { done: 'Saved.' });
});

load();
