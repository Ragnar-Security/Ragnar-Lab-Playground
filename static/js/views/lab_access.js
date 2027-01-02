/* The page "Lab access": who may launch which lab.
 *
 * The labs come from GET /templates, the choices from GET /admin/assignments.
 * A lab nobody is chosen for is open to everyone; once somebody is, only the
 * chosen people see it. The rules are those of app/lab_access.py. No page, no
 * requests; pages/lab_access.js does both. */

import { html } from '../core/dom.js';
import { rowButton, table } from '../core/ui.js';

/* How many names a row shows before it says "and 3 more" */
const NAMES_SHOWN = 2;

const personName = (person) => person.full_name ?? person.login_id;


/* Rows ==================================================================== */

function labKind(lab) {
  if (lab.koth_mode) return 'game';
  if (lab.admin_only) return 'staff';
  return lab.group_mode ? 'group' : 'lab';
}

function chosenPeople(assignments, name) {
  return assignments.filter((one) => one.deployment_group_name === name).map((one) => ({
    user: one.user_id,
    login_id: one.user_login_id,
    full_name: one.user_full_name,
    since: one.assigned_at,
  }));
}

/** One row per lab of the catalog, and one per lab that people are still chosen
 * for but that is not offered any more, so that the choice can be removed. */
export function accessRows(labs, assignments) {
  const listed = new Set(labs.map((lab) => lab.display_name));
  const gone = [...new Set(assignments.map((one) => one.deployment_group_name))]
    .filter((name) => !listed.has(name));
  /* Two labs of one name share one choice, so they are one row. */
  const offered = new Map(labs.map((lab) => [lab.display_name, labKind(lab)]));
  const all = [
    ...[...offered].map(([name, kind]) => ({ name, kind })),
    ...gone.map((name) => ({ name, kind: 'gone' })),
  ];
  return all.map(({ name, kind }) => ({ name, kind, chosen: chosenPeople(assignments, name) }));
}

/** True if students cannot launch the lab, whoever is chosen. */
export const isClosed = (row) => ['staff', 'game', 'gone'].includes(row.kind);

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
      { head: 'assigned', class: 'num', cell: (row) => row.chosen.length },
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

/** Title, text and button of the question before the last assignments of the
 * lab of a row are removed. */
export function everyoneQuestion(row) {
  const count = `${row.chosen.length} chosen ${row.chosen.length === 1 ? 'person' : 'people'}`;
  const removed = `The list of ${count} is removed.`;
  if (isClosed(row)) {
    const stays = row.kind === 'gone'
      ? `If the catalog offers ${row.name} again, it is open to everyone.`
      : `${row.name} stays for staff only.`;
    return {
      title: 'Remove saved assignments?',
      text: `${removed} ${stays}`,
      action: 'Remove saved assignments',
    };
  }
  const everyone = row.kind === 'group' ? 'Everyone in a group' : 'Everyone';
  return {
    title: 'Open it to everyone?',
    text: `${everyone} can launch ${row.name} again. ${removed}`,
    action: 'Open to everyone',
  };
}

/* Every student, and whoever is chosen, also if they are staff by now; the
 * chosen ones first, with the day they were chosen. */
function candidates(row, students) {
  const chosen = new Map(row.chosen.map((one) => [one.user, one.since]));
  return students.filter((one) => !one.is_admin || chosen.has(one.id))
    .map((one) => ({ ...one, isChosen: chosen.has(one.id), since: chosen.get(one.id) }))
    .sort((one, other) => other.isChosen - one.isChosen
      || personName(one).localeCompare(personName(other)));
}

/** The body of the "change" dialog. `note` is a sentence above it, for example
 * that the list has changed while it was open. */
export function accessDialog(row, students, note) {
  const option = (value, text, isChosen) => html`
    <label class="choice__option"><input type="radio" name="open" value="${value}" ${isChosen && 'checked'}>${text}</label>`;
  const heading = isClosed(row) ? 'saved assignments' : 'open to';
  return html`
    ${note && html`<p class="prose panel__section warn" role="alert">${note}</p>`}
    ${NOTES[row.kind] && html`<p class="prose panel__section">${NOTES[row.kind]}</p>`}
    <p class="label" id="open-label">${heading}</p>
    <div class="choice" role="radiogroup" aria-labelledby="open-label">
      ${option('everyone', isClosed(row) ? 'none' : 'everyone', !row.chosen.length)}
      ${option('chosen', 'chosen people', row.chosen.length > 0)}
    </div>
    <div class="panel__section" data-part="people">
      ${!row.chosen.length && !isClosed(row)
        && html`<p class="hint warn">Everyone else stops seeing this lab. Running labs stay.</p>`}
      <div class="field"><input type="search" data-part="find" aria-label="find a person" placeholder="find a person" autocomplete="off"></div>
      <ul class="options people">${candidates(row, students).map((person) => html`
        <li data-name="${`${personName(person)} ${person.login_id}`.toLowerCase()}">
          <label class="check check--cell">
            <input type="checkbox" name="person-${person.login_id}" ${person.isChosen && 'checked'}>
            <span>${personName(person)} <span class="weak">${person.login_id}${
              person.disabled && ', disabled'}${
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
 * - everyone  all assignments of this lab are removed
 * - chosen    assigned: the logins of everybody who shall be assigned */
export function accessChanges(row, values) {
  if (values.open !== 'chosen') return { mode: row.chosen.length ? 'everyone' : 'nothing' };
  const assigned = Object.entries(values)
    .filter(([name, isTicked]) => name.startsWith('person-') && isTicked)
    .map(([name]) => name.slice('person-'.length));
  if (!assigned.length) return { mode: 'nobody' };
  const had = new Set(row.chosen.map((one) => one.login_id));
  const isSame = assigned.length === had.size && assigned.every((login) => had.has(login));
  return isSame ? { mode: 'nothing' } : { mode: 'chosen', assigned };
}
