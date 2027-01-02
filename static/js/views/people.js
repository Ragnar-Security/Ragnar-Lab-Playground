/* The people page: accounts as the portal answers them (GET /admin/students/full)
 * become markup. No page, no requests; pages/people.js does both. */

import { formFields } from '../core/dialog.js';
import { html } from '../core/dom.js';
import { rowButton, table } from '../core/ui.js';

const DAY_MS = 24 * 60 * 60 * 1000;

/** "31 students, 2 staff", for the head of the page. */
export function peopleCounts(people) {
  const staff = people.filter((person) => person.is_admin).length;
  const students = people.length - staff;
  return `${students} ${students === 1 ? 'student' : 'students'}, ${staff} staff`;
}

/** When somebody last signed in, in words: never, today, yesterday, "Jan 2",
 * and with the year if it was another one. */
export function lastSignIn(iso, now) {
  if (!iso) return 'never';
  const then = new Date(iso);
  const midnight = (date) => new Date(date.getFullYear(), date.getMonth(), date.getDate());
  const days = Math.round((midnight(now) - midnight(then)) / DAY_MS);
  if (days <= 0) return 'today';
  if (days === 1) return 'yesterday';
  const year = then.getFullYear() === now.getFullYear() ? undefined : 'numeric';
  return then.toLocaleDateString('en-US', { month: 'short', day: 'numeric', year });
}

/* Never color alone: a disabled account also says so. */
function role(person) {
  const name = person.is_admin ? 'staff' : 'student';
  if (!person.disabled) return name;
  return person.is_admin ? 'staff, disabled' : 'disabled';
}

function network(person) {
  return `${person.entry_vlan_tag ?? '-'} / ${person.internal_vlan_tag ?? '-'}`;
}

function matches(person, filter) {
  const wanted = filter.trim().toLowerCase();
  return [person.login_id, person.full_name ?? ''].some((text) => text.toLowerCase().includes(wanted));
}

/** The table of all accounts that match `filter`. `now` is a Date. */
export function peopleTable(people, filter, now) {
  return table({
    label: 'Accounts',
    rows: people.filter((person) => matches(person, filter)),
    empty: people.length ? 'Nobody matches this filter.' : 'There are no accounts yet.',
    rowClass: (person) => person.disabled && 'is-off',
    columns: [
      { head: 'login', cell: (person) => person.login_id },
      { head: 'name', class: 'text', cell: (person) => person.full_name ?? '' },
      { head: 'role', class: 'short', cell: role },
      { head: 'network', class: 'soft short', wide: true, cell: network },
      {
        head: 'last sign-in',
        class: 'soft short',
        wide: true,
        cell: (person) => {
          const words = lastSignIn(person.last_login, now);
          return words === 'never' ? html`<span class="warn">never</span>` : words;
        },
      },
      { head: 'machines', class: 'num', cell: (person) => person.active_vm_count },
      {
        head: 'actions',
        class: 'row-actions',
        cell: (person) => rowButton('manage', person.login_id,
          { action: 'manage', id: person.id }, { opensDialog: true }),
      },
    ],
  });
}

/** The body of the "manage" dialog. Your own role and state cannot be changed
 * there, so that nobody locks themselves out with one click. */
export function personView(person, isSelf) {
  return html`
    <dl class="facts">
      <dt>login</dt><dd>${person.login_id}</dd>
      <dt>name</dt><dd class="text">${person.full_name ?? '(no name)'}</dd>
      ${person.email && html`<dt>email</dt><dd>${person.email}</dd>`}
      <dt>network</dt><dd>${network(person)}</dd>
      <dt>machines</dt><dd>${person.active_vm_count} running</dd>
    </dl>
    <div class="panel__section">
      ${formFields([
        {
          name: 'role',
          label: 'role',
          type: 'select',
          value: person.is_admin ? 'staff' : 'student',
          options: [{ value: 'student', label: 'student' }, { value: 'staff', label: 'staff' }],
          hint: 'Staff see and change everything, including other people\'s machines.',
          disabled: isSelf,
        },
        {
          name: 'state',
          label: 'state',
          type: 'select',
          value: person.disabled ? 'disabled' : 'active',
          options: [{ value: 'active', label: 'active' }, { value: 'disabled', label: 'disabled' }],
          hint: 'A disabled account is signed out and cannot sign in.',
          disabled: isSelf,
        },
      ])}
      ${isSelf && html`<p class="hint weak">Your own account: its role and state cannot be changed here.</p>`}
    </div>
    <div class="panel__section">
      <h3 class="label">password</h3>
      <p class="prose">A reset link works once and expires. A new link stops any earlier unused one.</p>
      <div class="panel__section" data-part="reset-link">
        <button class="button" type="button" data-part="create-link">Create reset link</button>
      </div>
    </div>`;
}

/** What the "manage" form changes, as the body of PUT /admin/students/<id>.
 * Only what differs: an untouched value must not overwrite a newer one. A
 * disabled field has no value. */
export function accountChanges(person, values) {
  const changes = {};
  if (values.role && (values.role === 'staff') !== person.is_admin) {
    changes.is_admin = values.role === 'staff';
  }
  if (values.state && (values.state === 'disabled') !== person.disabled) {
    changes.disabled = values.state === 'disabled';
  }
  return changes;
}

/** A new reset link. It is a credential: shown once, in this dialog only. It
 * stands in a field, so that it can be selected with the keyboard where the
 * browser does not let the page copy. The copy button reads it from there, so
 * that it is nowhere else in the page. */
export function resetLinkView(link, login, expiresAt) {
  return html`
    <label class="label" for="reset-link">reset link</label>
    <div class="field">
      <input id="reset-link" value="${link}" readonly spellcheck="false">
      <button class="button button--inline" type="button" data-part="copy-link" aria-label="copy the reset link">copy</button>
    </div>
    <p class="hint"><span class="warn">Shown only now.</span> Give it to ${login} directly. It works once and expires ${
      new Date(expiresAt).toLocaleString()}.</p>`;
}
