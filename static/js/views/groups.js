/* The groups page: what /admin/groups and the YAML preview answer becomes
 * markup, and the edit form becomes the next request. No page, no requests;
 * pages/groups.js does both. */

import { html } from '../core/dom.js';
import { rowButton, table } from '../core/ui.js';

const VLAN_FIELDS = ['entry_vlan_tag', 'internal_vlan_tag'];

const plural = (count, one, many) => `${count} ${count === 1 ? one : many}`;

export function memberCount(count) {
  return count ? plural(count, 'person', 'people') : 'empty';
}

/** The list at the left. Each entry is a button with data-group. */
export function groupList(groups, chosenId) {
  return html`
    <ul class="lab-list">${groups.map((group) => html`
      <li>
        <button class="lab" type="button" data-group="${group.id}" ${group.id === chosenId && html`aria-current="true"`}>
          <span class="lab__mark" aria-hidden="true">&gt;</span>
          <span class="lab__about">${group.display_name} <span class="weak">${group.name}</span></span>
          <span class="lab__fact ${group.member_count ? 'soft' : 'warn'}">${memberCount(group.member_count)}</span>
        </button>
      </li>`)}
    </ul>`;
}

/** What is true about one group, from GET /admin/groups/<id>. */
export function groupFacts(group) {
  const running = group.active_vm_count;
  return html`
    <dl class="facts">
      <dt>slug</dt><dd>${group.name}</dd>
      <dt>network</dt><dd>entry ${group.entry_vlan_tag ?? '-'}, internal ${group.internal_vlan_tag ?? '-'}</dd>
      <dt>machines</dt><dd>${running ? `${plural(running, 'machine', 'machines')} running` : 'none'}</dd>
      ${group.description && html`<dt>about</dt><dd class="text">${group.description}</dd>`}
    </dl>
    ${running > 0 && html`<p class="hint weak">VLAN changes are locked until these machines are destroyed.</p>`}`;
}

/** The members of one group, from GET /admin/groups/<id>/members. */
export function memberTable(members) {
  return table({
    label: 'Members of this group',
    rows: members,
    empty: 'This group has no members.',
    headless: true,
    columns: [
      { head: 'login', cell: (member) => member.user_login_id },
      { head: 'name', class: 'text', cell: (member) => member.user_full_name ?? '(no name)' },
      {
        head: 'actions',
        class: 'row-actions',
        cell: (member) => rowButton('remove', member.user_login_id,
          { action: 'remove', user: member.user_id }),
      },
    ],
  });
}

/** The fields of the "edit" dialog. The slug cannot change: it is part of the
 * name of every machine. */
export function editFields(group) {
  const locked = group.active_vm_count > 0;
  const vlan = (name, label) => ({
    name,
    label,
    type: 'number',
    value: group[name] ?? '',
    disabled: locked,
    hint: locked ? 'Locked while machines of this group run.' : undefined,
  });
  return [
    { name: 'display_name', label: 'name', value: group.display_name, required: true },
    { name: 'description', label: 'description', type: 'textarea', value: group.description ?? '' },
    vlan('entry_vlan_tag', 'entry VLAN'),
    vlan('internal_vlan_tag', 'internal VLAN'),
  ];
}

/** The body of PUT /admin/groups/<id>: only what was edited. `shown` holds
 * what the fields of the form showed when it opened, `values` what they hold
 * now, both by name. Sending the rest would undo what somebody else has changed
 * meanwhile, and naming a VLAN at all is refused while a deploy runs. A VLAN
 * field that is empty, or locked and so without a value, stays as it is. An
 * empty result means that there is nothing to save. */
export function groupChanges(shown, values) {
  const changes = {};
  for (const [name, value] of Object.entries(values)) {
    if (value === shown[name]) continue;
    if (!VLAN_FIELDS.includes(name)) changes[name] = value;
    else if (value) changes[name] = Number(value);
  }
  return changes;
}

/** Whether two YAML plans would do the same and say the same about it. */
export function isSamePlan(plan, other) {
  const content = ({ diff, errors, warnings }) => JSON.stringify([diff, errors, warnings]);
  return content(plan) === content(other);
}

/** The second question of a delete: `refusal` is the body of the 409 that
 * counts the machines in the way. */
export function destroyText(group, refusal) {
  const count = refusal.active_vm_count + (refusal.stranded_vm_count ?? 0);
  return `${group.display_name} still has machines. Its ${plural(count, 'machine is', 'machines are')} destroyed, `
    + 'then the group is deleted. This cannot be undone.';
}

function messages(list, word, kind) {
  return list.length > 0 && html`
    <ul class="messages">${list.map((message) => html`
      <li><span class="${kind}">${word}</span> <span class="prose">${message}</span></li>`)}
    </ul>`;
}

/** The YAML plan, from POST /admin/groups/yaml/preview: what would change, and
 * what stops or warns. Buttons with data-action apply and discard. */
export function planView(plan, fileName) {
  const { groups_to_add: adds, groups_to_update: updates, members_to_set_by_group: members } = plan.diff;
  const rows = [
    ...adds.map((group) => ({ ...group, change: 'add' })),
    ...updates.map((group) => ({ ...group, change: 'update' })),
  ];
  const canApply = !plan.errors.length && rows.length > 0;

  let summary = `Ready to apply ${plural(rows.length, 'change', 'changes')}. Members of these groups become exactly the ones in the file.`;
  if (plan.errors.length) summary = 'Fix the errors and upload the file again. Nothing can be applied.';
  else if (!rows.length) summary = 'No changes: the file matches the groups as they are.';

  return html`
    <div class="panel__head">
      <h2 id="plan-title">Plan from ${fileName}</h2>
      <div class="actions">
        <button class="button" type="button" data-action="discard">Discard</button>
        ${canApply && html`<button class="button button--main" type="button" data-action="apply" aria-haspopup="dialog">Apply changes</button>`}
      </div>
    </div>
    ${(plan.errors.length > 0 || plan.warnings.length > 0) && html`
      <div class="panel__body">
        ${messages(plan.errors, 'error', 'bad')}
        ${messages(plan.warnings, 'warning', 'warn')}
      </div>`}
    ${rows.length > 0 && table({
      label: 'Changes to groups',
      rows,
      columns: [
        { head: 'group', cell: (row) => html`${row.display_name} <span class="weak">${row.name}</span>` },
        { head: 'change', class: 'short', cell: (row) => row.change },
        {
          head: 'members',
          cell: (row) => (members[row.name] ?? []).join(', ') || html`<span class="weak">no members</span>`,
        },
        { head: 'network', class: 'soft short', cell: (row) => `${row.entry_vlan_tag} / ${row.internal_vlan_tag}` },
      ],
    })}
    <div class="panel__foot"><p class="prose">${summary}</p></div>`;
}
