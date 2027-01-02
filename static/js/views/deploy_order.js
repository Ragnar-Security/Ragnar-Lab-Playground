/* "Where labs run" on the settings page: the answer of GET /admin/deploy-order
 * becomes markup. It shows, for every order in which places are tried, their
 * state and how full they are, and what went past the first one. No page, no
 * requests; pages/settings.js does both. */

import { html } from '../core/dom.js';
import { table } from '../core/ui.js';

const OUTCOMES = {
  placed: 'went to a later place',
  no_room: 'no place had room',
  stopped: 'stopped: staff must act',
  failed: 'failed while creating',
};

const STATE_KINDS = { up: 'ok', down: 'bad' };

const time = (iso) => new Date(iso).toLocaleString('en-US',
  { month: 'short', day: 'numeric', hour: '2-digit', minute: '2-digit', hourCycle: 'h23' });


/* Orders ================================================================== */

/* "3 of 10 machines" with a meter; what could not be read is "unknown". */
function use({ unit, used, limit }) {
  const amount = unit === 'machines' ? `${limit} machines` : `${limit} % of the memory`;
  return html`<div>${used !== null && html`<meter class="meter" min="0" max="${limit}" value="${used}"></meter> `}${
    used ?? 'unknown'} of ${amount}</div>`;
}

function stateCell(state, trouble) {
  return html`<span class="${STATE_KINDS[state] ?? 'warn'}">${state}</span>${
    trouble && html` <span class="soft">since ${time(trouble.since)}: ${trouble.reason}</span>`}`;
}

function orderTable(order, troubles) {
  const name = order.name ?? 'Every lab without its own order';
  return html`
    <div class="panel__body">
      <h3>${name}</h3>
      <p class="prose">If a place is down, ${
        order.on_unavailable === 'stop' ? 'the lab waits for it' : 'the next one is used'}.</p>
    </div>
    ${table({
      label: `Order of places for ${name}`,
      rows: order.tiers,
      columns: [
        { head: 'order', class: 'short', cell: (tier) => tier.tier },
        { head: 'place', cell: (tier) => tier.backend },
        { head: 'state', cell: (tier) => stateCell(tier.state, troubles.get(tier.backend)) },
        {
          head: 'in use',
          cell: (tier) => (tier.uses.length
            ? tier.uses.map(use) : html`<span class="weak">no limit of its own</span>`),
        },
      ],
    })}`;
}


/* Lists =================================================================== */

/* A small heading and a table, or nothing without rows */
function section(title, rows, columns) {
  return rows.length > 0 && html`
    <div class="panel__body"><h3>${title}</h3></div>
    ${table({ label: title, rows, columns })}`;
}

function messages(list, word, kind) {
  return list.map((message) => html`<li><span class="${kind}">${word}</span> <span class="prose">${message}</span></li>`);
}

/* The portal has one entry per machine, and a launch may have several. */
function unsettledLine(count) {
  const machines = count === 1 ? '1 machine' : `${count} machines`;
  /* The link has a line of its own, so that it does not break in the middle. */
  return html`<div class="panel__foot">
    <p class="prose">The outcome of the launch is not known for ${machines}.</p>
    <p><a class="link" href="/machines">See the machines page</a></p></div>`;
}

/** The whole panel, or null if the site has no deploy_order and there is
 * nothing left over from one. */
export function deployOrderView(data) {
  const {
    orders, catalog_errors: errors, catalog_notes: notes, backends, live, counts, events, unsettled, days,
  } = data;
  if (![orders, errors, notes, live, counts, events, unsettled].some((list) => list.length)) return null;

  const down = backends.filter((backend) => backend.state !== 'up');
  const troubles = new Map(down.map((backend) => [backend.backend, backend]));
  const ordered = new Set(orders.flatMap((order) => order.tiers.map((tier) => tier.backend)));
  return html`
    <section class="panel" aria-labelledby="order-title">
      <div class="panel__head">
        <div>
          <h2 id="order-title">Where labs run</h2>
          <p class="prose">A new lab goes to the first place that is up and has room.</p>
        </div>
      </div>
      ${(errors.length > 0 || notes.length > 0) && html`
        <div class="panel__body">
          <ul class="messages">${messages(errors, 'error', 'bad')}${messages(notes, 'note', 'warn')}</ul>
        </div>`}
      ${orders.map((order) => orderTable(order, troubles))}
      ${section('Other places that cannot be used', down.filter((backend) => !ordered.has(backend.backend)), [
        { head: 'place', cell: (backend) => backend.backend },
        { head: 'state', cell: (backend) => stateCell(backend.state, backend) },
      ])}
      ${section('Past the first place, or waiting to be removed', live, [
        { head: 'owner', cell: (lab) => lab.owner },
        { head: 'lab', cell: (lab) => lab.deployment_group },
        { head: 'place', cell: (lab) => lab.backend },
        { head: 'tier', class: 'num', cell: (lab) => lab.tier ?? '-' },
        { head: 'machines', class: 'num', cell: (lab) => lab.machines },
        {
          head: 'note',
          class: 'text',
          cell: (lab) => lab.replaced && 'replaced; destroyed when its place is back',
        },
      ])}
      ${section(`Last ${days} days`, counts, [
        { head: 'lab', cell: (count) => count.deployment_group },
        { head: 'outcome', cell: (count) => OUTCOMES[count.outcome] ?? count.outcome },
        { head: 'place', cell: (count) => count.backend ?? '-' },
        { head: 'launches', class: 'num', cell: (count) => count.count },
      ])}
      ${section('Most recent', events, [
        { head: 'time', class: 'soft short', cell: (event) => time(event.at) },
        { head: 'owner', cell: (event) => event.owner },
        { head: 'lab', cell: (event) => event.deployment_group },
        { head: 'outcome', cell: (event) => OUTCOMES[event.outcome] ?? event.outcome },
        { head: 'place', cell: (event) => event.backend ?? '-' },
        {
          head: 'passed over',
          class: 'text',
          cell: (event) => event.skipped.map(
            (one) => html`<div>${one.backend} ${one.state}: ${one.reason}</div>`),
        },
        { head: 'detail', class: 'text', cell: (event) => event.detail },
      ])}
      ${unsettled.length > 0 && unsettledLine(unsettled.length)}
    </section>`;
}
