/* The machines page: every machine, for staff.
 *
 * A machine is one record of GET /admin/vms. The answer of
 * GET /api/labs?scope=all adds what only the place it runs on knows: address,
 * state and time left. machineRows() puts the two together by the number of the
 * record, and works without the second answer too, so that the list shows at
 * once. No page, no requests; pages/machines.js does both. */

import { clockTime } from '../core/connection.js';
import { html } from '../core/dom.js';
import { countdown, rowButton, table } from '../core/ui.js';
import { jobView } from './jobs.js';
import { hostState } from './path.js';

/* The names of the records of a launch that failed and is being removed start
 * with this. */
const LEFTOVER = 'failed-deploy-leftover/';

const plural = (count, one, many) => `${count} ${count === 1 ? one : many}`;


/* Rows ==================================================================== */

/** Names one machine. Its record and its number may be used again for another
 * one, so neither of them is enough, and the portal is sent all three. */
export const machineKey = ({ id, vmid, launch }) => `${id}/${vmid}/${launch}`;

/* The facts about each machine that the labs hold, by its key */
function factsByMachine(labs) {
  const facts = new Map();
  for (const lab of labs ?? []) {
    for (const host of lab.hosts) {
      const { record_id: id, vmid } = host.staff;
      facts.set(machineKey({ id, vmid, launch: lab.launch }), { lab, host });
    }
  }
  return facts;
}

/** One row per record. `labs` is null while it has not arrived. */
export function machineRows(records, labs) {
  const facts = factsByMachine(labs);
  return records.map((record) => {
    const key = machineKey(record);
    const { lab, host } = facts.get(key) ?? {};
    const isLeftover = record.template_name.startsWith(LEFTOVER);
    const name = record.template_name.slice(isLeftover ? LEFTOVER.length : 0);
    const split = name.lastIndexOf('/');
    return {
      key,
      id: record.id,
      launch: record.launch,
      host: host?.name ?? name.slice(split + 1),
      lab: lab?.name ?? name.slice(0, split),
      owner: lab?.staff.owner ?? record.student_name,
      group: lab?.group ?? null,
      state: host?.state ?? null,
      address: host?.address ?? null,
      backend: record.backend,
      region: lab?.runs_on?.region ?? null,
      place: lab?.runs_on?.name ?? record.backend,
      node: record.node,
      vmid: record.vmid,
      /* What the place it runs on calls the machine */
      vmName: record.vm_name,
      /* A cloud machine's record does not hold its size. */
      size: record.backend === 'proxmox' && record.memory
        ? `${record.cores} cores, ${record.memory} MB` : null,
      tier: record.deploy_tier ?? null,
      isReplaced: Boolean(record.replaced_at),
      isLeftover,
      /* The game page runs these. */
      isGame: Boolean(record.game_managed_expiry),
      secondsLeft: lab?.seconds_left ?? null,
      expiresAt: record.expires_at ?? null,
      notices: lab?.notices ?? [],
      removedAt: record.destroyed ? record.destroyed_at : null,
    };
  });
}

/* Words that a person may look for, besides the columns */
function marks(row) {
  return [
    row.tier > 1 && `tier ${row.tier}`,
    row.isReplaced && 'replaced',
    row.isLeftover && 'being removed',
  ].filter(Boolean);
}

/* What "key:value" compares the value with */
function filterKeys(row) {
  return {
    owner: [row.owner, row.group],
    lab: [row.lab],
    host: [row.host],
    node: [row.node],
    on: [row.backend, row.place],
  };
}

function lower(values) {
  return values.filter((value) => value !== null && value !== undefined)
    .map((value) => String(value).toLowerCase());
}

/** The rows that match every word of `text`. "owner:", "lab:", "host:",
 * "node:" and "on:" match the start of that value; any other word matches
 * anywhere in a row. */
export function filterRows(rows, text) {
  const words = text.toLowerCase().split(/\s+/).filter(Boolean);
  if (!words.length) return rows;
  return rows.filter((row) => {
    const keys = filterKeys(row);
    const all = lower([...Object.values(keys).flat(), row.vmName, row.region, row.vmid, row.address,
      row.state && hostState(row.state).word, ...marks(row)]);
    return words.every((word) => {
      const colon = word.indexOf(':');
      const key = word.slice(0, colon);
      if (colon < 0 || !Object.hasOwn(keys, key)) return all.some((value) => value.includes(word));
      const wanted = word.slice(colon + 1);
      return lower(keys[key]).some((value) => value.startsWith(wanted));
    });
  });
}

/** "5 up, 3 owners", for the head of the page. */
export function headCounts(rows, isRemoved) {
  const owners = plural(new Set(rows.map((row) => row.owner)).size, 'owner', 'owners');
  if (isRemoved) return `${rows.length} removed, ${owners}`;
  if (rows.some((row) => row.state)) {
    return `${rows.filter((row) => row.state === 'up').length} up, ${owners}`;
  }
  return `${plural(rows.length, 'machine', 'machines')}, ${owners}`;
}


/* Table =================================================================== */

const nameOf = (row) => `${row.host} of ${row.owner}`;

/* The name of a row's controls. Somebody may have the same host twice, so the
 * machine number tells them apart. */
const controlName = (row) => `${nameOf(row)}, machine ${row.vmid}`;

function hostCell(row, selected, isRemoved) {
  const words = marks(row).map((mark) => html` <span class="warn">${mark}</span>`);
  if (isRemoved || row.isGame) return html`${row.host}${words}`;
  return html`
    <label class="check check--cell">
      <input type="checkbox" data-select="${row.key}" aria-label="select ${controlName(row)}"
        ${selected.has(row.key) && 'checked'}>
      <span>${row.host}</span>
    </label>${words}`;
}

/* "up" needs no word next to an address, and without the labs no state is known. */
function addressCell(row) {
  if (!row.state || row.state === 'up') return row.address;
  const { word, color } = hostState(row.state);
  return html`${row.address} <span class="${color}">${word}</span>`;
}

function runsOnCell(row) {
  return html`${row.backend} ${row.region ?? row.node}
    <span class="weak">vmid ${row.vmid}${row.size && `, ${row.size}`}</span>
    <div class="weak">${row.vmName}</div>`;
}

/* The portal's own clock, as it has written it down */
function wallTime(iso) {
  return iso && new Date(iso).toLocaleString('en-US',
    { month: 'short', day: 'numeric', hour: '2-digit', minute: '2-digit', hourCycle: 'h23' });
}

function leftCell(row) {
  if (row.isGame) return html`<span class="soft">until the game ends</span>`;
  if (row.secondsLeft === null) {
    return row.expiresAt && html`<span class="soft">until ${wallTime(row.expiresAt)}</span>`;
  }
  if (row.secondsLeft <= 0) return html`<span class="warn">time is up</span>`;
  return html`<span class="${row.secondsLeft < 3600 && 'warn'}">${
    countdown(row.secondsLeft, { short: true })}</span>`;
}

function actionsCell(row) {
  if (row.isGame) {
    return html`<a class="button button--inline" href="/admin/koth"
      aria-label="game page, ${controlName(row)}">game page</a>`;
  }
  const button = (action) => rowButton(action, controlName(row), { action, machine: row.key }, { opensDialog: true });
  /* The portal does not extend a machine that is to be removed. */
  return html`${!row.isReplaced && !row.isLeftover && button('extend')} ${button('destroy')}`;
}

/** The table of `rows`. Options:
 *
 * - selected   keys of the machines whose box is ticked
 * - isRemoved  true for the list of removed machines, which offers nothing
 * - total      how many machines there are before the filter */
export function machineTable(rows, { selected = [], isRemoved = false, total = rows.length } = {}) {
  const ticked = new Set(selected);
  const nothing = isRemoved ? 'No machine has been removed.' : 'No machines are running.';
  return table({
    label: isRemoved ? 'Removed machines' : 'Running machines',
    rows,
    empty: total ? 'No machine matches this filter.' : nothing,
    rowKey: (row) => row.key,
    columns: [
      { head: 'host', cell: (row) => hostCell(row, ticked, isRemoved) },
      {
        head: 'owner',
        cell: (row) => html`${row.owner}${row.group && html` <span class="weak">${row.group}</span>`}`,
      },
      { head: 'lab', class: 'soft', wide: true, cell: (row) => row.lab },
      !isRemoved && { head: 'address', class: 'short', cell: addressCell },
      { head: 'runs on', class: 'soft', wide: true, cell: runsOnCell },
      isRemoved
        ? { head: 'removed', class: 'soft short', cell: (row) => wallTime(row.removedAt) }
        : { head: 'left', class: 'short', cell: leftCell },
      !isRemoved && { head: 'actions', class: 'row-actions', cell: actionsCell },
    ].filter(Boolean),
  });
}

/** What the portal says about the labs of these rows, for example that their
 * place does not answer: each sentence once, with the labs it is about. That a
 * lab is being replaced stands in its rows. */
export function noticesView(rows) {
  const about = new Map();
  for (const row of rows) {
    for (const { kind, text } of row.notices) {
      if (kind === 'replaced') continue;
      if (!about.has(text)) about.set(text, new Set());
      about.get(text).add(`${row.lab} of ${row.owner}`);
    }
  }
  if (!about.size) return null;
  return html`${[...about].map(([text, labs], index) => html`
    <p class="prose warn" data-key="notice-${index}">${[...labs].join(', ')}: ${text}</p>`)}`;
}

/** One machine in a list of machines that something is about to happen to. */
export function namedMachine(row) {
  return html`${nameOf(row)} <span class="weak">${row.lab}, machine ${row.vmid}</span>`;
}

/** Title and text of the question before `rows` are destroyed. It names the
 * machines, so that the answer is about exactly these. */
export function destroyQuestion(rows) {
  const owners = new Set(rows.map((row) => row.owner)).size;
  return {
    title: `Destroy ${plural(rows.length, 'machine', 'machines')}?`,
    body: html`
      <p class="prose">${plural(rows.length, 'machine', 'machines')} of ${plural(owners, 'owner', 'owners')}
        ${rows.length === 1 ? 'is' : 'are'} deleted with everything on ${rows.length === 1 ? 'it' : 'them'}.
        This cannot be undone.</p>
      <ul class="panel__section">${rows.map((row) => html`<li>${namedMachine(row)}</li>`)}</ul>`,
  };
}


/* Jobs and launches ======================================================= */

/* What runs comes first, then what nobody knows about. */
const JOB_ORDER = { running: 0, unconfirmed: 1, failed: 2 };

/** The jobs that are not done, each as a panel. `busy` holds the ids of jobs
 * that the page is sending something for, and `lastSeen` the time of the last
 * answer while there is no newer one. */
export function jobsView(jobs, busy, lastSeen = null) {
  return html`${jobs.filter((job) => job.state !== 'done')
    .sort((one, other) => JOB_ORDER[one.state] - JOB_ORDER[other.state])
    .map((job) => jobView(job, { isBusy: busy.has(job.id), lastSeen }))}`;
}

/* Where to look: a number alone does not say on which node or in which zone. */
const whereabouts = (launch) => launch.machines.map(({ vmid, node }) => `${vmid} on ${node}`);

/* What the portal has found, and when it can settle the launch by itself. Without
 * that time it may be any minute, or never, if only staff can tell. */
function lastLook(launch) {
  return html`${launch.last_look ?? 'not looked yet'}${launch.next_look && html`
    <div class="weak">settled at ${clockTime(new Date(launch.next_look))} at the earliest</div>`}`;
}

/** The launches that nobody has confirmed, or null if there are none. */
export function unsettledView(launches) {
  if (!launches.length) return null;
  return html`
    <section class="panel" data-key="unsettled" aria-labelledby="unsettled-title">
      <div class="panel__head">
        <div>
          <h2 id="unsettled-title">Not settled</h2>
          <p class="prose">The portal does not know whether these launches left a machine. Each one
            counts against the machine limit until that is settled.</p>
        </div>
      </div>
      ${table({
        label: 'Launches that are not settled',
        rows: launches,
        rowKey: (launch) => launch.deployment,
        columns: [
          { head: 'lab', cell: (launch) => launch.lab },
          { head: 'owner', cell: (launch) => launch.owner },
          { head: 'place', class: 'short', cell: (launch) => launch.place },
          {
            head: 'machines',
            class: 'short',
            cell: (launch) => launch.machines.map(
              (machine) => html`<div>${machine.vmid} on ${machine.node}</div>`),
          },
          { head: 'since', class: 'soft short', cell: (launch) => wallTime(launch.since) },
          { head: 'last look', class: 'text', cell: lastLook },
          {
            head: 'actions',
            class: 'row-actions',
            cell: (launch) => rowButton('clear', `${launch.lab} of ${launch.owner}`,
              { action: 'clear', deployment: launch.deployment }, { opensDialog: true }),
          },
        ],
      })}
    </section>`;
}

/** The question before a launch is closed without proof. */
export function clearQuestion(launch) {
  const isOne = launch.machines.length === 1;
  return `Check at ${launch.place} that no machine with number ${whereabouts(launch).join(' or ')} exists. `
    + `The portal stops looking for ${isOne ? 'it' : 'them'}, and ${launch.owner} can launch again.`;
}
