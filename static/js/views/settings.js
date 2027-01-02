/* The settings page: the results of the test alerts (POST /admin/test-alerts) and
 * the problems of the lab catalog (GET /templates) become markup. No page, no
 * requests; pages/settings.js does both. */

import { html } from '../core/dom.js';
import { table } from '../core/ui.js';

/* The channels in the order they are shown, with the names of the portal.
 * `asked` are the ones the person can switch off. */
const CHANNELS = [
  { key: 'file', name: 'log file' },
  { key: 'database', name: 'database' },
  { key: 'email', name: 'email', optional: true },
  { key: 'webhook', name: 'webhook', optional: true },
];

const STATUSES = {
  sent: { word: 'sent', kind: 'ok' },
  partial: { word: 'partly sent', kind: 'warn' },
  skipped: { word: 'skipped', kind: 'weak' },
  failed: { word: 'failed', kind: 'bad' },
};

const UNKNOWN = { word: 'unknown', kind: 'warn' };

/** One row per channel that was tested. `asked` lists the optional channels
 * that were switched on. */
export function alertResults(results, asked) {
  const rows = CHANNELS
    .filter((channel) => !channel.optional || asked.includes(channel.key))
    .map((channel) => ({ ...channel, ...results[channel.key] }));
  const isFine = rows.every((row) => row.status === 'sent');
  return html`
    <div class="panel__body">
      ${isFine
        ? html`<p class="prose ok">Every channel sent the test.</p>`
        : html`<p class="prose warn">Not every channel sent the test. The portal log has the details of a failure.</p>`}
    </div>
    ${table({
      label: 'Results of the test',
      rows,
      columns: [
        { head: 'channel', cell: (row) => row.name },
        {
          head: 'result',
          cell: (row) => {
            const { word, kind } = STATUSES[row.status] ?? UNKNOWN;
            return html`<span class="${kind}">${word}</span>`;
          },
        },
        { head: 'reason', class: 'text', cell: (row) => row.error ?? '' },
      ],
    })}
    <div class="panel__foot"><p class="prose">Check that each message marked sent has arrived.</p></div>`;
}

function catalogList(messages, word, kind) {
  return html`${messages.map((message) => html`
    <li><span class="${kind}">${word}</span> <span class="prose">${message}</span></li>`)}`;
}

/** What is wrong with the lab catalog: `errors`, and `notes` about parts a lab
 * cannot use. */
export function catalogView(errors, notes = []) {
  if (!errors.length && !notes.length) {
    return html`<div class="panel__body"><p class="prose">The lab catalog has no errors.</p></div>`;
  }
  return html`
    <div class="panel__body">
      <ul class="messages">${catalogList(errors, 'error', 'bad')}${catalogList(notes, 'note', 'warn')}</ul>
    </div>`;
}
