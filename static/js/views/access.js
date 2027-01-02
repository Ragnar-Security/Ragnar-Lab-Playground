/* The access page: who may launch which lab.
 *
 * The labs come from GET /templates, the choices from GET /admin/assignments.
 * A lab nobody is chosen for is open to everyone; once somebody is, only the
 * chosen people see it. The rules are those of app/lab_access.py. No page, no
 * requests; pages/access.js does both. */

import { html } from '../core/dom.js';
import { rowButton, table } from '../core/ui.js';

/* How many names a row shows before it says "and 3 more" */
const NAMES_SHOWN = 2;

const personName = (person) => person.full_name ?? person.login_id;


/* Rows ==================================================================== */

function kindOf(lab) {
  if (lab.koth_mode) return 'game';
  if (lab.admin_only) return 'staff';
  return lab.group_mode ? 'group' : 'lab';
}

function chosenPeople(assignments, name) {
  return assignments.filter((one) => one.deployment_group_name === name).map((one) => ({
    assignment: one.id,
    user: one.user_id,
    login_id: one.user_login_id,
    full_name: one.user_full_name,
    since: one.assigned_at,
  }));
}

/* How many people can launch the lab, or null if that says nothing */
function reach(kind, chosen, students, groups) {
  if (kind === 'staff') return students.filter((one) => one.is_admin).length;
  if (kind === 'game') return null;
  if (chosen.length) return chosen.length;
  if (kind === 'group') return groups.reduce((sum, group) => sum + group.member_count, 0);
  return students.filter((one) => !one.is_admin).length;
}

/** One row per lab of the catalog, and one per lab that people are still chosen
 * for but that is not offered any more, so that the choice can be removed. */
export function accessRows(labs, assignments, students, groups) {
  const listed = new Set(labs.map((lab) => lab.display_name));
  const gone = [...new Set(assignments.map((one) => one.deployment_group_name))]
    .filter((name) => !listed.has(name));
  /* Two labs of one name share one choice, so they are one row. */
  const offered = new Map(labs.map((lab) => [lab.display_name, kindOf(lab)]));
  const all = [
    ...[...offered].map(([name, kind]) => ({ name, kind })),
    ...gone.map((name) => ({ name, kind: 'gone' })),
  ];
  return all.map(({ name, kind }) => {
    const chosen = chosenPeople(assignments, name);
    return { name, kind, chosen, people: reach(kind, chosen, students, groups) };
  });
}

function names(chosen) {
  const shown = chosen.slice(0, NAMES_SHOWN).map(personName).join(', ');
  const more = chosen.length - NAMES_SHOWN;
  return more > 0 ? `${shown} and ${more} more` : shown;
}

/** Who the lab of a row is open to, in words. */
export function openTo(row) {
  switch (row.kind) {
    case 'staff': return 'staff only';
    case 'game': return 'staff only, used by the game';
    case 'gone': return `not offered now; chosen: ${names(row.chosen)}`;
    default: break;
  }
  if (row.chosen.length) return names(row.chosen);
  return row.kind === 'group' ? 'everyone in a group' : 'everyone';
}


/* Table =================================================================== */

function matches(row, filter) {
  const wanted = filter.trim().toLowerCase();
  return [row.name, ...row.chosen.flatMap((one) => [one.login_id, one.full_name ?? ''])]
    .some((text) => text.toLowerCase().includes(wanted));
}

/** The table of the rows that match `filter`: the name of a lab or of a chosen
 * person. */
export function accessTable(rows, filter) {
  return table({
    label: 'Who may launch which lab',
    rows: rows.filter((row) => matches(row, filter)),
    empty: rows.length ? 'No lab matches this filter.' : 'The catalog offers no labs.',
    rowKey: (row) => row.name,
    columns: [
      { head: 'lab', cell: (row) => row.name },
      {
        head: 'open to',
        class: 'text',
        cell: (row) => {
          const isStaffOnly = row.kind === 'staff' || row.kind === 'game';
          return isStaffOnly ? html`<span class="warn">${openTo(row)}</span>` : openTo(row);
        },
      },
      { head: 'people', class: 'num', cell: (row) => row.people },
      {
        head: 'actions',
        class: 'row-actions',
        cell: (row) => rowButton('change', row.name, { action: 'change', lab: row.name },
          { opensDialog: true }),
      },
    ],
  });
}


/* Dialog ================================================================== */

const NOTES = {
  staff: 'This lab is for staff only (set in the lab catalog). Who is chosen here has no effect while that is so.',
  game: 'This lab belongs to the game. Who is chosen here has no effect.',
  gone: 'The catalog does not offer this lab now. The choice counts again if it does.',
  group: 'Only people who are in a group can launch it, chosen or not.',
};

const day = (iso) => new Date(iso).toLocaleDateString('en-US',
  { month: 'short', day: 'numeric', year: 'numeric' });

/* Every student, and whoever is chosen, also if they are staff by now; the
 * chosen ones first, with the day they were chosen. */
function candidates(row, students) {
  const chosen = new Map(row.chosen.map((one) => [one.user, one.since]));
  return students.filter((one) => !one.is_admin || chosen.has(one.id))
    .map((one) => ({ ...one, isChosen: chosen.has(one.id), since: chosen.get(one.id) }))
    .sort((one, other) => other.isChosen - one.isChosen
      || personName(one).localeCompare(personName(other)));
}

/** The body of the "change" dialog. */
export function accessDialog(row, students) {
  const option = (value, text, isChosen) => html`
    <label class="choice__option"><input type="radio" name="open" value="${value}" ${isChosen && 'checked'}>${text}</label>`;
  return html`
    ${NOTES[row.kind] && html`<p class="prose panel__section">${NOTES[row.kind]}</p>`}
    <p class="label" id="open-label">open to</p>
    <div class="choice" role="radiogroup" aria-labelledby="open-label">
      ${option('everyone', 'everyone', !row.chosen.length)}
      ${option('chosen', 'chosen people', row.chosen.length > 0)}
    </div>
    <div class="panel__section" data-part="people">
      ${!row.chosen.length && html`<p class="hint warn">Everyone else stops seeing this lab. Running labs stay.</p>`}
      <div class="field"><input type="search" data-part="find" aria-label="find a person" placeholder="find a person" autocomplete="off"></div>
      <ul class="options people">${candidates(row, students).map((person) => html`
        <li data-name="${`${personName(person)} ${person.login_id}`.toLowerCase()}">
          <label class="check check--cell">
            <input type="checkbox" name="person-${person.id}" ${person.isChosen && 'checked'}>
            <span>${personName(person)} <span class="weak">${person.login_id}${
              person.isChosen && `, chosen ${day(person.since)}`}</span></span>
          </label>
        </li>`)}
      </ul>
    </div>`;
}

/** What the form of the dialog changes. `mode` is
 *
 * - nothing   as it was
 * - nobody    "chosen people", but nobody is: the lab would be open to everyone
 * - everyone  all choices of this lab are removed
 * - chosen    add: the ids of people, remove: the ids of assignments
 *
 * Only what differs from what the dialog showed is named, so that a choice that
 * somebody else has made meanwhile stays. */
export function accessChanges(row, values) {
  if (values.open !== 'chosen') return { mode: row.chosen.length ? 'everyone' : 'nothing' };
  const wanted = new Set(Object.entries(values)
    .filter(([name, isTicked]) => name.startsWith('person-') && isTicked)
    .map(([name]) => Number(name.slice('person-'.length))));
  if (!wanted.size) return { mode: 'nobody' };
  const had = new Set(row.chosen.map((one) => one.user));
  const add = [...wanted].filter((id) => !had.has(id));
  const remove = row.chosen.filter((one) => !wanted.has(one.user)).map((one) => one.assignment);
  return add.length || remove.length ? { mode: 'chosen', add, remove } : { mode: 'nothing' };
}
