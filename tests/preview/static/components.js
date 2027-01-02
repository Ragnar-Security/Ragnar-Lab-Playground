/* The parts of the components page that are built in the browser. */

import { html, render } from '/static/js/core/dom.js';
import { ApiError } from '/static/js/core/api.js';
import { confirmDialog, formDialog, formFields, openDialog } from '/static/js/core/dialog.js';
import {
  copyButton, copyText, countdown, duration, elapsed, notice, rowButton, table,
} from '/static/js/core/ui.js';
import { patch } from '/static/js/core/patch.js';
import { followTerminals } from '/static/js/pages/terminals.js';
import { terminalView } from '/static/js/views/terminal.js';

const byId = (id) => document.getElementById(id);
const { long: LONG, hostile: HOSTILE } = byId('names').dataset;


/* Times =================================================================== */

render(byId('clock'), countdown(5047));
render(byId('times'), html`
  ${countdown(2530)} left, ${countdown(200_000, { short: true })} left, ${elapsed(72)} so far,
  stopped after ${duration(151)}`);


/* Tables ================================================================== */

/* Adds a table to the panel whose heading has this id. */
function addTable(headingId, options) {
  const place = document.createElement('div');
  render(place, table({ label: byId(headingId).textContent, ...options }));
  byId(headingId).closest('.panel').append(...place.childNodes);
}

addTable('table-hosts', {
  columns: [
    { head: 'host', cell: (host) => host.name },
    { head: 'address', cell: (host) => host.address, class: 'short' },
    {
      head: 'start here',
      cell: ({ command }) => command
        && html`<div class="command"><code>${command}</code>${copyButton(command)}</div>`,
    },
  ],
  rows: [
    { name: 'attacker', address: '10.0.0.12', command: 'ssh student@10.0.0.12' },
    { name: 'files', address: '10.0.1.xxx' },
    { name: HOSTILE, address: '10.0.1.13', command: `xfreerdp3 /v:10.0.1.13 /u:${LONG}` },
  ],
});

addTable('table-machines', {
  columns: [
    { head: 'host', cell: (machine) => machine.name },
    { head: 'owner', cell: (machine) => machine.owner },
    { head: 'lab', cell: (machine) => machine.lab, class: 'soft', wide: true },
    { head: 'address', cell: (machine) => machine.address, class: 'short' },
    { head: 'runs on', cell: (machine) => machine.place, class: 'soft', wide: true },
    { head: 'left', cell: (machine) => countdown(machine.left, { short: true }), class: 'short' },
    {
      head: 'actions',
      cell: ({ name }) => html`${rowButton('extend', name, { action: 'extend' })} ${
        rowButton('destroy', name, { action: 'destroy' })}`,
      class: 'row-actions',
    },
  ],
  rows: [
    { name: 'attacker', owner: 'student01', lab: 'scan', address: '10.0.0.12', place: 'gcp us-east1', left: 14_220 },
    { name: LONG, owner: LONG, lab: HOSTILE, address: '10.0.0.13', place: 'proxmox node1', left: 2520 },
  ],
});

addTable('table-people', {
  columns: [
    { head: 'login', cell: (person) => person.login },
    { head: 'name', cell: (person) => person.name, class: 'text' },
    { head: 'role', cell: (person) => person.role, class: 'short', wide: true },
    { head: 'labs', cell: (person) => person.labs, class: 'num' },
    { head: 'actions', cell: ({ login }) => rowButton('manage', login), class: 'row-actions' },
  ],
  rows: [
    { login: 'student01', name: 'Sam Sample', role: 'student', labs: 1 },
    { login: LONG, name: HOSTILE, role: 'student', labs: 12 },
    { login: 'student04', name: 'Lee Former', role: 'disabled', labs: 0 },
  ],
  rowClass: (person) => person.role === 'disabled' && 'is-off',
});

addTable('table-score', {
  stack: false,
  headless: true,
  columns: [
    { head: 'place', cell: (team) => team.place },
    {
      head: 'team',
      cell: (team) => html`<span class="team" data-team="${team.color}">${team.name}</span>
        ${team.mine && html`<span class="weak">you</span>`}`,
    },
    { head: 'points', cell: (team) => team.points, class: 'num' },
  ],
  rows: [
    { place: 1, name: 'Night Shift', color: 'blue', points: 148.5, mine: true },
    { place: 2, name: LONG, color: 'orange', points: 131 },
  ],
  rowClass: (team) => team.mine && 'is-mine',
});

addTable('table-empty', { columns: [], rows: [], empty: 'You have no labs.' });


/* Terminals =============================================================== */

const AT = '2027-01-01T10:00:00-05:00';
const line = (key, kind, seconds, text, more = {}) => ({ key, kind, at: AT, seconds, text, who: null, ...more });

const KINDS = [
  line(1, 'prompt', 0, 'launch Small Domain', { who: 'student01' }),
  line(2, 'begin', 2, `create ${HOSTILE}`),
  line(3, 'fail', 140, `create ${LONG}: no answer from the server it runs on`),
  line(4, 'unclear', 151, 'remove the network: the portal does not know whether this was finished'),
  line(5, 'prompt', 0, 'launch Small Domain'),
  line(6, 'connection', null, 'the portal does not answer since 10:04; this page is checking by itself'),
  line(7, 'note', 200, 'the time is up, Small Domain was removed'),
  line(8, 'ok', 3702, 'Small Domain runs', { until: '2027-01-02T12:00:00-05:00' }),
];
patch(byId('terminal-kinds'), terminalView({
  id: 'kinds', lab: 'Small Domain', lines: KINDS, report: 'Small Domain, launch of today' }));

const growing = [line(1, 'prompt', 0, 'launch Pivot Lab', { who: 'student01' })];
function grow() {
  const number = growing.length;
  growing.push(line(number + 1, number % 2 ? 'begin' : 'ok', number * 7, `create host${Math.ceil(number / 2)}`));
  patch(byId('terminal-grows'), terminalView({ id: 'grows', lab: 'Pivot Lab', lines: growing, isBusy: true }));
}
followTerminals(byId('terminal-grows'));
followTerminals(byId('terminal-kinds'));
while (growing.length < 20) grow();
setInterval(() => { if (growing.length < 60) grow(); }, 3000);


/* Dialogs and notices ===================================================== */

const showAnswer = (answer) => { byId('answer').textContent = `Answer: ${JSON.stringify(answer)}`; };

byId('open-confirm').addEventListener('click', async () => {
  showAnswer(await confirmDialog({
    title: 'Extend this lab?', text: `${LONG} runs one hour longer.`, action: 'Extend',
  }));
});

byId('open-danger').addEventListener('click', async () => {
  showAnswer(await confirmDialog({
    title: `Destroy ${HOSTILE}?`, text: 'Its 3 machines are deleted.', action: 'Destroy', danger: true,
  }));
});

/* The name "taken" is refused, as the portal would do it. */
byId('open-form').addEventListener('click', async () => {
  showAnswer(await formDialog({
    title: 'New group',
    text: 'A group shares its labs.',
    action: 'Create',
    fields: [
      { name: 'name', label: 'name', required: true, hint: 'Try "taken" to see an error.' },
      { name: 'minutes', label: 'minutes', type: 'number', value: 15, attributes: { min: 1 } },
      { name: 'role', label: 'role', type: 'select', value: 'b', options: [{ value: 'a', label: HOSTILE }, { value: 'b', label: LONG }] },
      { name: 'note', label: 'note', type: 'textarea', value: HOSTILE },
      { name: 'network', label: 'network', value: '121', disabled: true },
      { name: 'open', label: 'Open to everyone', type: 'checkbox', value: true },
    ],
    send: async (values) => {
      if (values.name === 'taken') throw new Error('This name is taken.');
    },
  }));
});

/* Own content, and a result that stays open: a link that is shown once. It is
 * fetched when the button is pressed and gone from the page afterwards. */
byId('open-result').addEventListener('click', async () => {
  showAnswer(await openDialog({
    title: 'Manage student01',
    body: html`
      <p class="prose">A link lets this person choose a new password.</p>
      ${formFields([{ name: 'minutes', label: 'valid for (minutes)', type: 'number', value: 60 }])}`,
    action: 'Create link',
    send: async (values, dialog) => {
      const link = 'https://portal.example.edu/reset-password#token=example-only';
      dialog.show(html`
        <p class="prose">Send this link to the person. It is shown only now.</p>
        <div class="command command--block"><code>${link}</code>
          <button class="button button--inline" type="button" id="copy-link">copy</button></div>`);
      const button = byId('copy-link');
      button.addEventListener('click', () => copyText(link, button));
    },
  }));
});

/* The answer gets lost. The first time nobody knows what happened; with the
 * name "check", the page finds out that nothing was done. */
byId('open-lost').addEventListener('click', async () => {
  showAnswer(await formDialog({
    title: 'Lost answer',
    action: 'Save',
    fields: [{ name: 'name', label: 'name', value: 'check' }],
    send: async () => {
      throw new ApiError('The portal did not confirm this. It may have worked: look before you try again.', { lost: true });
    },
    check: async (values) => (values.name === 'check' ? false : null),
  }));
});

byId('show-notice').addEventListener('click', () => notice('The main action was used.'));
byId('notice-ok').addEventListener('click', () => notice('The lab runs one hour longer.'));
byId('notice-warn').addEventListener('click', () => notice(`${HOSTILE} ${LONG}`, 'warn'));
byId('notice-bad').addEventListener('click', () => notice('The portal did not answer.', 'bad'));


/* List with details ======================================================= */

const list = byId('list');
for (const entry of list.querySelectorAll('.lab')) {
  entry.addEventListener('click', () => {
    list.querySelector('[aria-current]').removeAttribute('aria-current');
    entry.setAttribute('aria-current', 'true');
    list.classList.add('is-open');
  });
}
byId('close-details').addEventListener('click', () => list.classList.remove('is-open'));
