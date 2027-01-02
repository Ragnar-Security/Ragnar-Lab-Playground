"""What the staff pages put on the screen: their views, run in Node.

A view takes what the portal answered and returns markup or the next request's
data. It touches no page and asks nothing, so Node can run it."""

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

from tests.js_views import clock_time
from tests.lab_api import case, cases
from tests.terminals import boxes_of

VIEWS = Path(__file__).resolve().parent.parent / 'static' / 'js' / 'views'
HOSTILE = '<img src=x onerror="alert(1)">'
ESCAPED = '&lt;img src=x onerror=&quot;alert(1)&quot;&gt;'


def _run(module, call, **values):
    """The result of `call`, an expression that sees the view module as `view`
    and the keyword arguments as `input`. Markup comes back as text."""
    node = shutil.which('node')
    if node is None:
        pytest.skip('node is required to execute static/js')
    script = f"""
      const Markup = (await import({json.dumps((VIEWS.parent / 'core' / 'dom.js').as_uri())})).html``.constructor;
      const view = await import({json.dumps((VIEWS / f'{module}.js').as_uri())});
      const input = {json.dumps(values)};
      const result = {call};
      process.stdout.write(JSON.stringify(
        result instanceof Markup ? String(result) : result ?? null));"""
    done = subprocess.run([node, '--input-type=module', '-e', script], capture_output=True,
                          text=True, encoding='utf-8', timeout=30)
    assert done.returncode == 0, done.stderr
    return json.loads(done.stdout)


def _assert_text_only(markup):
    """The hostile name is on the page, and only as text."""
    assert ESCAPED in markup
    assert '<img' not in markup


# ---- People ------------------------------------------------------------------

def _person(login, **values):
    return {'id': 7, 'login_id': login, 'full_name': 'Sam Sample', 'email': None,
            'is_admin': False, 'disabled': False, 'entry_vlan_tag': 111,
            'internal_vlan_tag': 311, 'last_login': None, 'active_vm_count': 0, **values}


def _people_table(people, filter='', now='2027-01-15T12:00:00'):
    return _run('people', 'view.peopleTable(input.people, input.filter, new Date(input.now))',
                people=people, filter=filter, now=now)


def test_the_people_table_shows_every_account_with_its_details():
    markup = _people_table([_person('student01', active_vm_count=3), _person(
        'teacher', id=8, is_admin=True, entry_vlan_tag=None, internal_vlan_tag=None)])
    for text in ('student01', 'Sam Sample', '111 / 311', '- / -', 'student', 'staff', 'never',
                 'aria-label="manage student01" aria-haspopup="dialog"', 'data-id="7"', '>3<'):
        assert text in markup


def test_names_of_people_are_text():
    _assert_text_only(_people_table([_person(HOSTILE, full_name=HOSTILE)]))


# Catches a disabled account that only a grey color tells apart.
def test_a_disabled_account_says_so_in_words():
    markup = _people_table([_person('former', disabled=True)])
    assert 'class="is-off"' in markup and '>disabled<' in markup
    assert '>staff, disabled<' in _people_table([_person('former', disabled=True, is_admin=True)])


def test_the_filter_matches_login_or_name_whatever_the_case():
    people = [_person('jdoe', full_name='Jane Doe'), _person('rroe', full_name='Richard Roe', id=8),
              _person('nameless', full_name=None, id=9)]
    for filter, found in (('JDOE', ['jdoe']), ('richard', ['rroe']), (' roe ', ['rroe']),
                          ('name', ['nameless'])):
        markup = _people_table(people, filter)
        assert [person['login_id'] for person in people
                if f'manage {person["login_id"]}"' in markup] == found


def test_an_empty_table_and_a_filter_without_matches_say_so():
    assert 'There are no accounts yet.' in _people_table([])
    assert 'Nobody matches this filter.' in _people_table([_person('jdoe')], 'zzz')


@pytest.mark.parametrize('last_login, words', [
    (None, 'never'), ('2027-01-15T08:00:00', 'today'), ('2027-01-14T23:59:00', 'yesterday'),
    ('2027-01-02T10:00:00', 'Jan 2'), ('2026-12-02T10:00:00', 'Dec 2, 2026'),
])
def test_the_last_sign_in_is_said_in_words(last_login, words):
    assert _run('people', 'view.lastSignIn(input.at, new Date(input.now))',
                at=last_login, now='2027-01-15T12:00:00') == words


def test_the_head_counts_students_and_staff():
    people = [_person('a'), _person('b'), _person('c', is_admin=True)]
    assert _run('people', 'view.peopleCounts(input.people)', people=people) == '2 students, 1 staff'
    assert _run('people', 'view.peopleCounts(input.people)', people=people[:1]) == '1 student, 0 staff'


def test_the_manage_dialog_offers_the_current_role_and_state():
    markup = _run('people', 'view.personView(input.person, false)',
                  person=_person('jdoe', is_admin=True, disabled=True, email='jdoe@example.edu'))
    assert 'value="staff" selected' in markup and 'value="disabled" selected' in markup
    assert 'jdoe@example.edu' in markup and 'data-part="create-link"' in markup
    assert '\n    disabled ' not in markup


# Catches staff who lock themselves out with one click.
def test_the_manage_dialog_does_not_change_your_own_role_or_state():
    markup = _run('people', 'view.personView(input.person, true)', person=_person('me', is_admin=True))
    selects = markup.split('<select')[1:]
    assert len(selects) == 2 and all('disabled' in select.split('>')[0] for select in selects)
    assert 'Your own account' in markup


def test_the_manage_dialog_shows_names_as_text():
    _assert_text_only(_run('people', 'view.personView(input.person, false)',
                           person=_person(HOSTILE, full_name=HOSTILE, email=HOSTILE)))


# Only what was changed is sent: a role nobody touched must not be written back.
@pytest.mark.parametrize('values, changes', [
    ({'role': 'student', 'state': 'active'}, {}),
    ({'role': 'staff', 'state': 'active'}, {'is_admin': True}),
    ({'role': 'student', 'state': 'disabled'}, {'disabled': True}),
    ({}, {}),
])
def test_only_changed_account_settings_are_sent(values, changes):
    assert _run('people', 'view.accountChanges(input.person, input.values)',
                person=_person('jdoe'), values=values) == changes


# The link is a credential: on the page as text only, in no attribute that
# outlives the dialog's content.
def test_a_reset_link_is_shown_as_text_once():
    link = 'https://portal.example/reset-password#token=SECRET-TOKEN'
    markup = _run('people', 'view.resetLinkView(input.link, input.login, input.expires)',
                  link=link, login=HOSTILE, expires='2027-01-02T12:00:00+00:00')
    assert markup.count('SECRET-TOKEN') == 1
    # A field that can be selected with the keyboard, where copying is not possible.
    assert '<label class="label" for="reset-link">reset link</label>' in markup
    assert f'<input id="reset-link" value="{link}" readonly' in markup
    assert 'Shown only now.' in markup and 'works once and expires' in markup
    _assert_text_only(markup)


# ---- Groups ------------------------------------------------------------------

def _group(**values):
    return {'id': 7, 'name': 'team-7', 'display_name': 'Team Seven', 'description': None,
            'entry_vlan_tag': 121, 'internal_vlan_tag': 321, 'member_count': 2,
            'active_vm_count': 0, **values}


@pytest.mark.parametrize('count, words', [(0, 'empty'), (1, '1 person'), (4, '4 people')])
def test_member_counts(count, words):
    assert _run('groups', 'view.memberCount(input.count)', count=count) == words


def test_the_group_list_marks_the_chosen_group():
    markup = _run('groups', 'view.groupList(input.groups, 8)',
                  groups=[_group(), _group(id=8, name='team-8', member_count=0)])
    assert markup.count('aria-current="true"') == 1
    assert 'data-group="8" aria-current="true"' in markup
    assert '2 people' in markup and 'empty' in markup


def test_the_group_details_show_slug_network_and_machines():
    markup = _run('groups', 'view.groupFacts(input.group)', group=_group(active_vm_count=3))
    for text in ('team-7', 'entry 121, internal 321', '3 machines', 'VLAN changes are locked'):
        assert text in markup
    assert 'none' in _run('groups', 'view.groupFacts(input.group)', group=_group())


def test_names_and_descriptions_of_groups_are_text():
    group = _group(name=HOSTILE, display_name=HOSTILE, description=HOSTILE)
    members = [{'user_id': 3, 'user_login_id': HOSTILE, 'user_full_name': HOSTILE}]
    _assert_text_only(_run('groups', 'view.groupList([input.group], 7)', group=group))
    _assert_text_only(_run('groups', 'view.groupFacts(input.group)', group=group))
    _assert_text_only(_run('groups', 'view.memberTable(input.members)', members=members))
    plan = _plan(adds=[_group(name=HOSTILE, display_name=HOSTILE)],
                 members={HOSTILE: [HOSTILE]}, errors=[HOSTILE], warnings=[HOSTILE])
    _assert_text_only(_run('groups', 'view.planView(input.plan, input.file)', plan=plan, file=HOSTILE))


def test_the_member_table_offers_to_remove_each_member():
    markup = _run('groups', 'view.memberTable(input.members)', members=[
        {'user_id': 3, 'user_login_id': 'jdoe', 'user_full_name': None}])
    assert 'aria-label="remove jdoe"' in markup and 'data-user="3"' in markup
    assert '(no name)' in markup
    assert 'This group has no members.' in _run('groups', 'view.memberTable([])')


def _form(group):
    """What the "edit" dialog of `group` shows at the start, as its fields hold it."""
    return {'display_name': group['display_name'], 'description': group['description'] or '',
            'entry_vlan_tag': str(group['entry_vlan_tag']),
            'internal_vlan_tag': str(group['internal_vlan_tag'])}


def _changes(shown, values):
    return _run('groups', 'view.groupChanges(input.shown, input.values)', shown=shown, values=values)


def test_the_edit_fields_lock_the_vlans_while_machines_run():
    for running, locked in ((0, False), (2, True)):
        fields = {field['name']: field for field in _run(
            'groups', 'view.editFields(input.group)', group=_group(active_vm_count=running))}
        assert fields['entry_vlan_tag']['disabled'] is locked
        assert fields['internal_vlan_tag']['disabled'] is locked
        assert fields['entry_vlan_tag']['value'] == 121


# Catches an edit that writes back old values over somebody else's newer ones,
# and names a VLAN nobody touched, which is refused during a deploy.
@pytest.mark.parametrize('edited, changes', [
    ({}, {}),
    ({'description': 'New'}, {'description': 'New'}),
    ({'display_name': 'Renamed'}, {'display_name': 'Renamed'}),
    ({'entry_vlan_tag': '122'}, {'entry_vlan_tag': 122}),
    ({'internal_vlan_tag': '322'}, {'internal_vlan_tag': 322}),
    ({'entry_vlan_tag': ''}, {}),
])
def test_only_what_was_edited_is_sent(edited, changes):
    shown = _form(_group(description='Old'))
    assert _changes(shown, {**shown, **edited}) == changes


# A locked field has no value when the form is sent.
def test_locked_vlans_are_never_sent():
    shown = _form(_group())
    values = {'display_name': 'Renamed', 'description': ''}
    assert _changes(shown, values) == {'display_name': 'Renamed'}


@pytest.mark.parametrize('refusal, words', [
    ({'active_vm_count': 2, 'stranded_vm_count': 0}, 'Its 2 machines are destroyed'),
    ({'active_vm_count': 0, 'stranded_vm_count': 1}, 'Its 1 machine is destroyed'),
    ({'active_vm_count': 2, 'stranded_vm_count': 1}, 'Its 3 machines are destroyed'),
])
def test_the_second_question_of_a_delete_counts_every_machine(refusal, words):
    assert words in _run('groups', 'view.destroyText(input.group, input.refusal)',
                         group=_group(), refusal=refusal)


def _plan(adds=(), updates=(), members=None, errors=(), warnings=()):
    return {'plan_token': 'x', 'errors': list(errors), 'warnings': list(warnings), 'diff': {
        'groups_to_add': list(adds), 'groups_to_update': list(updates),
        'members_to_set_by_group': members or {}}}


def _plan_view(**values):
    return _run('groups', 'view.planView(input.plan, "groups.yaml")', plan=_plan(**values))


def test_a_plan_says_what_would_change():
    markup = _plan_view(adds=[_group(name='new-one')], updates=[_group(name='old-one')],
                        members={'new-one': ['jdoe', 'rroe']}, warnings=['login x has no account'])
    for text in ('new-one', 'add', 'old-one', 'update', 'jdoe, rroe', 'no members', '121 / 321',
                 'warning', 'login x has no account', 'data-action="apply"', '2 changes'):
        assert text in markup


def test_a_plan_with_errors_or_without_changes_cannot_be_applied():
    broken = _plan_view(adds=[_group()], errors=['group team-7: VLAN pool exhausted'])
    assert 'data-action="apply"' not in broken
    assert 'VLAN pool exhausted' in broken and 'error' in broken
    same = _plan_view()
    assert 'data-action="apply"' not in same
    assert 'No changes' in same
    for markup in (broken, same):
        assert 'data-action="discard"' in markup


def test_a_plan_is_the_same_only_if_it_changes_and_warns_the_same():
    def same(other):
        return _run('groups', 'view.isSamePlan(input.plan, input.other)',
                    plan=_plan(updates=[_group()], members={'team-7': ['jdoe']}), other=other)

    assert same(_plan(updates=[_group()], members={'team-7': ['jdoe']})) is True
    for other in (_plan(updates=[_group(), _group(name='team-8')], members={'team-7': ['jdoe']}),
                  _plan(updates=[_group()], members={'team-7': ['jdoe', 'rroe']}),
                  _plan(updates=[_group()], members={'team-7': ['jdoe']}, warnings=['new']),
                  _plan(updates=[_group()], members={'team-7': ['jdoe']}, errors=['new'])):
        assert same(other) is False


# ---- Settings ----------------------------------------------------------------

def _alerts(asked=('email', 'webhook'), **results):
    channels = {name: {'status': 'sent'} for name in ('file', 'database', 'email', 'webhook')}
    channels.update(results)
    return _run('settings', 'view.alertResults(input.results, input.asked)',
                results=channels, asked=list(asked))


def _row(markup, channel):
    [row] = [row for row in markup.split('<tr') if f'>{channel}<' in row]
    return row


def test_test_alerts_tell_skipped_from_sent_and_failed():
    markup = _alerts(email={'status': 'skipped', 'error': 'Email is not configured'},
                     webhook={'status': 'failed', 'error': 'HTTPError, HTTP 404 <b>'})
    assert '>skipped<' in _row(markup, 'email') and 'Email is not configured' in _row(markup, 'email')
    assert '>failed<' in _row(markup, 'webhook') and 'HTTPError, HTTP 404 &lt;b&gt;' in _row(markup, 'webhook')
    assert '>sent<' in _row(markup, 'log file') and '>sent<' in _row(markup, 'database')
    assert 'class="ok">Every channel sent the test.' not in markup


def test_test_alerts_are_fine_only_when_every_channel_sent():
    assert 'Every channel sent the test.' in _alerts()
    partial = _alerts(email={'status': 'partial', 'error': 'refused gone@example.edu'})
    assert '>partly sent<' in partial and 'Every channel sent the test.' not in partial
    assert 'Every channel sent the test.' not in _alerts(webhook={'status': 'skipped'})
    assert '>unknown<' in _alerts(webhook={'status': 'odd'})


def test_only_requested_channels_are_listed():
    markup = _alerts(asked=('webhook',), email={'status': 'skipped', 'error': 'Not requested'})
    assert '>email<' not in markup and 'Every channel sent the test.' in markup


def test_the_catalog_lists_errors_and_notes_as_text():
    markup = _run('settings', 'view.catalogView([input.error], [input.note])', error=HOSTILE, note='tier 2 is off')
    _assert_text_only(markup)
    assert 'tier 2 is off' in markup and 'error' in markup and 'note' in markup
    assert 'The lab catalog has no errors.' in _run('settings', 'view.catalogView([], [])')


# ---- Machines ----------------------------------------------------------------

def _record(record_id, template='Pivot Lab/attacker', owner='student01', **values):
    """A machine as GET /admin/vms has it."""
    return {'id': record_id, 'vmid': 9000 + record_id, 'vm_name': f'student-{owner}-x', 'node': 'node1',
            'vm_type': 'qemu', 'backend': 'proxmox', 'template_name': template, 'student_name': owner,
            'memory': 4096, 'cores': 2, 'destroyed': False, 'destroyed_at': None, 'launch': 'a' * 32,
            **values}


def _records(*names):
    """The records behind examples of labs.json, as seed and portal have them."""
    records = []
    for name in names:
        lab = case('labs', name)['lab']
        replaced = any(notice['kind'] == 'replaced' for notice in lab['notices'])
        for host in lab['hosts']:
            numbers = host['staff']
            records.append(_record(
                numbers['record_id'], f"{lab['name']}/{host['name']}", lab['staff']['owner'],
                vmid=numbers['vmid'], launch=lab['launch'], node=numbers['node'], backend=lab['runs_on']['kind'],
                deploy_tier=numbers['tier'], replaced_at='2027-01-01T09:00:00' if replaced else None,
                game_managed_expiry=lab['until_game_ends']))
    return records


def _labs(*names):
    return [case('labs', name)['lab'] for name in names]


def _rows(records, labs=None):
    return _run('machines', 'view.machineRows(input.records, input.labs)', records=records, labs=labs)


def _machine_table(records, labs=None, **options):
    return _run('machines', 'view.machineTable(view.machineRows(input.records, input.labs), input.options)',
                records=records, labs=labs, options={'selected': [], **options})


def _table_row(markup, record_id):
    [row] = [row for row in markup.split('<tr') if f'data-key="{record_id}/' in row]
    return row


def test_a_machine_is_shown_before_and_after_the_labs_have_arrived():
    first = _table_row(_machine_table(_records('all_up')), 1)
    for text in ('>attacker<', '>student<', 'Pivot Lab', 'proxmox node1', 'vmid 9001'):
        assert text in first
    assert '10.101.4.12' not in first and 'data-seconds-left' not in first

    later = _table_row(_machine_table(_records('all_up'), _labs('all_up')), 1)
    assert '10.101.4.12' in later and 'data-seconds-left="14261"' in later
    assert '2 cores, 4096 MB' in later


def test_a_state_other_than_up_is_said_in_words():
    for name, word in (('all_replaced', 'unknown'), ('all_leftover', 'off')):
        records, labs = _records(name), _labs(name)
        assert f'>{word}<' in _machine_table(records, labs), name


# A lab whose place does not answer says why, once, with whose lab it is.
def test_what_the_portal_says_about_a_lab_is_shown():
    records, labs = _records('all_unreachable'), _labs('all_unreachable')
    markup = _run('machines', 'view.noticesView(view.machineRows(input.records, input.labs))',
                  records=records, labs=labs)
    [notice] = labs[0]['notices']
    assert markup.count(notice['text']) == 1
    assert f"{labs[0]['name']} of {labs[0]['staff']['owner']}" in markup
    assert not _run('machines', 'view.noticesView(view.machineRows(input.records, input.labs))',
                    records=_records('all_up'), labs=_labs('all_up'))


# The record holds when the machine ends, also while nothing else can be read.
def test_the_end_of_a_machine_is_shown_without_the_labs():
    records = [_record(1, expires_at='2027-01-02T14:30:00')]
    assert 'until Jan 2, 14:30' in _table_row(_machine_table(records), 1)


# Today's list names each machine as the place it runs on does.
def test_the_machine_name_of_the_place_is_shown_and_can_be_searched():
    records = [_record(1), _record(2, vm_name='student-zed-web01')]
    assert 'student-zed-web01' in _table_row(_machine_table(records), 2)
    assert _run('machines', 'view.filterRows(view.machineRows(input.records, null), "zed-web")'
                '.map((row) => row.id)', records=records) == [2]


# Catches words that only the label of a column or a color would carry.
def test_tier_replaced_and_leftovers_are_words():
    replaced = _machine_table(_records('all_replaced'), _labs('all_replaced'))
    assert '>tier 2<' in replaced and '>replaced<' in replaced
    assert 'data-action="extend"' not in replaced and 'data-action="destroy"' in replaced

    records = _records('all_leftover')
    records[0]['template_name'] = 'failed-deploy-leftover/' + records[0]['template_name']
    leftover = _machine_table(records, _labs('all_leftover'))
    assert '>being removed<' in leftover and 'failed-deploy-leftover' not in leftover
    assert 'data-action="extend"' not in leftover


# The game page runs a game's machines; here they can only be looked at.
def test_the_machines_of_a_game_have_no_actions_here():
    markup = _machine_table(_records('all_game'), _labs('all_game'))
    assert 'until the game ends' in markup and 'href="/admin/koth"' in markup
    assert 'data-action=' not in markup and 'data-select' not in markup


def test_cloud_machines_show_their_region_and_no_invented_size():
    records = [_record(5, backend='gcp', node='us-east1-b', memory=4096, cores=2)]
    lab = case('labs', 'all_up')['lab']
    lab['runs_on'] = {'kind': 'gcp', 'name': 'Google Cloud', 'region': 'us-east1'}
    lab['launch'] = records[0]['launch']
    lab['hosts'][0]['staff'].update(record_id=5, vmid=records[0]['vmid'])
    markup = _machine_table(records, [lab])
    assert 'gcp us-east1' in markup and 'cores' not in markup


def test_names_on_the_machine_list_are_text():
    records = [_record(1, f'{HOSTILE}/{HOSTILE}', HOSTILE, node=HOSTILE)]
    _assert_text_only(_machine_table(records))


def test_a_ticked_box_follows_the_machine_not_the_row():
    records = _records('all_up')
    key = f"2/{records[1]['vmid']}/{records[1]['launch']}"
    markup = _machine_table(records, selected=[key])
    assert 'checked' in _table_row(markup, 2) and 'checked' not in _table_row(markup, 1)
    assert f'data-select="{key}"' in _table_row(markup, 2)


# Catches the address and the time of a machine at another one, which has got its
# row or its number since the labs were asked about.
@pytest.mark.parametrize('now', [{'launch': 'f' * 32}, {'vmid': 9099}])
def test_facts_about_an_earlier_machine_are_not_shown_at_the_next(now):
    [record, *_others] = _records('all_up')
    assert '10.101.4.12' in _machine_table([record], _labs('all_up'))
    assert '10.101.4.12' not in _machine_table([{**record, **now}], _labs('all_up'))


def _filtered(text):
    records = _records('all_up', 'all_masked', 'all_game')
    labs = _labs('all_up', 'all_masked', 'all_game')
    return _run('machines', 'view.filterRows(view.machineRows(input.records, input.labs), input.text)'
                '.map((row) => row.id)', records=records, labs=labs, text=text)


@pytest.mark.parametrize('text, ids', [
    ('', [1, 2, 3, 11, 12, 13, 20, 21, 22]),
    ('owner:student0', [11, 12, 13]),
    ('owner:STUDENT host:web', [2]),
    ('lab:pivot', [1, 2, 3]),
    ('lab:lab', []),
    ('host:dc', [11]),
    ('node:node1 on:prox small', [11, 12, 13]),
    ('10.101.5', [13]),
    ('9022', [22]),
    ('on:gcp', []),
])
def test_the_machine_filter(text, ids):
    assert _filtered(text) == ids


def test_the_head_counts_machines_that_are_up_and_their_owners():
    def counts(labs, removed=False):
        return _run('machines', 'view.headCounts(view.machineRows(input.records, input.labs), input.removed)',
                    records=_records('all_up', 'all_leftover'), labs=labs, removed=removed)

    assert counts(None) == '4 machines, 2 owners'
    assert counts(_labs('all_up', 'all_leftover')) == '3 up, 2 owners'
    assert counts(None, removed=True) == '4 removed, 2 owners'


def test_removed_machines_show_when_and_offer_nothing():
    markup = _machine_table([_record(1, destroyed=True, destroyed_at='2027-01-01T08:30:00')],
                            isRemoved=True)
    assert 'Jan 1' in markup
    assert 'data-action=' not in markup and 'data-select' not in markup


def test_an_empty_list_and_a_filter_without_matches_say_so():
    assert 'No machines are running.' in _machine_table([], total=0)
    assert 'No machine matches this filter.' in _machine_table([], total=3)
    assert 'No machine has been removed.' in _machine_table([], total=0, isRemoved=True)


# Two buttons of one name cannot be told apart by somebody who hears them.
def test_the_controls_of_each_machine_have_their_own_name():
    markup = _machine_table([_record(1), _record(2)])
    for number in (9001, 9002):
        for control in ('select', 'extend', 'destroy'):
            assert markup.count(f'aria-label="{control} attacker of student01, machine {number}"') == 1


# A confirmation has to name what it was opened for.
def test_the_destroy_question_counts_and_names_the_machines():
    def ask(*records):
        return _run('machines', '(({ title, body }) => ({ title, body: String(body) }))'
                    '(view.destroyQuestion(view.machineRows(input.records, null)))', records=records)

    question = ask(_record(1), _record(2, 'Pivot Lab/web01'), _record(3, 'Small Domain/dc01', HOSTILE))
    assert question['title'] == 'Destroy 3 machines?'
    assert '3 machines of 2 owners are deleted' in ' '.join(question['body'].split())
    assert 'attacker of student01' in question['body'] and 'web01 of student01' in question['body']
    _assert_text_only(question['body'])
    one = ask(_record(1))
    assert one['title'] == 'Destroy 1 machine?'
    assert '1 machine of 1 owner is deleted with everything on it.' in ' '.join(one['body'].split())


def test_jobs_that_are_not_done_are_shown_with_their_staff_details():
    jobs = [case('jobs', name)['job'] for name in ('done', 'staff_failed', 'staff_running')]
    markup = _run('machines', 'view.jobsView(input.jobs, input.terminals)', jobs=jobs, terminals=boxes_of(jobs))
    assert markup.count('<section class="panel"') == 2
    assert markup.index(jobs[2]['id']) < markup.index(jobs[1]['id'])  # what runs comes first
    assert jobs[1]['staff']['starter'] in markup
    assert jobs[0]['id'] not in markup


def _unsettled(*names):
    return [case('unsettled', name)['unsettled'] for name in names]


def test_unsettled_launches_say_what_is_known_and_can_be_cleared():
    launches = _unsettled('after_restart', 'not_listed', 'hostile_name')
    markup = _run('machines', 'view.unsettledView(input.launches)', launches=launches)
    for text in ('Not settled', 'Proxmox', 'AWS', '9102 on node1', '9103 on node1', 'not looked yet',
                 'not listed, but it may still appear', 'counts against the machine limit',
                 f"settled at {clock_time(launches[1]['next_look'])} at the earliest"):
        assert text in markup
    assert markup.count('at the earliest') == 1
    assert f'data-deployment="{launches[0]["deployment"]}"' in markup
    assert '<img' not in markup and '&lt;img src=x onerror=' in markup
    assert _run('machines', 'view.unsettledView([])') is None


def test_the_question_before_clearing_names_place_numbers_and_owner():
    def question(name):
        return _run('machines', 'view.clearQuestion(input.launch)', launch=_unsettled(name)[0])

    assert question('after_restart') == (
        'Check at Proxmox that no machine with number 9102 on node1 or 9103 on node1 exists. The '
        'portal stops looking for them, and student02 can launch again.')
    assert question('not_listed') == (
        'Check at AWS that no machine with number 9105 on us-east-1a exists. The portal stops '
        'looking for it, and student03 can launch again.')


# ---- Access ------------------------------------------------------------------

def _lab(name, **values):
    return {'display_name': name, 'group_mode': False, 'koth_mode': False, 'admin_only': False, **values}


def _assignment(number, lab, user, full_name=None):
    return {'id': number, 'user_id': user, 'deployment_group_name': lab,
            'user_login_id': f'student{user}', 'user_full_name': full_name,
            'assigned_at': '2027-01-01T10:00:00'}


STUDENTS = [{'id': number, 'login_id': f'student{number}', 'full_name': name, 'is_admin': admin}
            for number, name, admin in ((1, 'Sam Sample', False), (2, 'Robin Test', False),
                                        (3, 'Kim Keeper', True), (4, None, False), (5, 'Lee Last', False))]


def _access_rows(labs, assignments=()):
    return _run('access', 'view.accessRows(input.labs, input.assignments)',
                labs=labs, assignments=list(assignments))


def test_who_a_lab_is_open_to():
    labs = [_lab('Open'), _lab('Team', group_mode=True), _lab('Secret', admin_only=True),
            _lab('Arena', koth_mode=True, group_mode=True), _lab('Chosen')]
    assignments = [_assignment(1, 'Chosen', 1, 'Sam Sample'), _assignment(2, 'Chosen', 2, 'Robin Test'),
                   _assignment(3, 'Chosen', 4), _assignment(4, 'Old Lab', 5, 'Lee Last')]
    rows = _access_rows(labs, assignments)
    words = {row['name']: _run('access', 'view.openTo(input.row)', row=row) for row in rows}
    assert words == {
        'Open': 'everyone',
        'Team': 'everyone in a group',
        'Secret': 'staff only',
        'Arena': 'staff only, used by the game',
        'Chosen': 'Sam Sample, Robin Test and 1 more',
        # Assigned, but no longer on offer: it can still be seen and removed.
        'Old Lab': 'not offered now; chosen: Lee Last',
    }


# Who can launch a lab depends on groups and accounts that the page does not
# weigh, so the number is that of the assignments and says so.
def test_the_access_table_counts_who_is_assigned():
    rows = _access_rows([_lab('Team', group_mode=True), _lab('Secret', admin_only=True)],
                        [_assignment(1, 'Secret', 1, 'Sam Sample')])
    markup = _run('access', 'view.accessTable(input.rows, "")', rows=rows)
    assert '>assigned</th>' in markup and '>people<' not in markup
    assert re.findall(r'class="num" data-label="assigned">(\d*)</td>', markup) == ['0', '1']


@pytest.mark.parametrize('lab, title, action, says', [
    (_lab('Recon'), 'Open it to everyone?', 'Open to everyone', 'Everyone can launch Recon again.'),
    (_lab('Recon', group_mode=True), 'Open it to everyone?', 'Open to everyone',
     'Everyone in a group can launch Recon again.'),
    (_lab('Recon', admin_only=True), 'Remove saved assignments?', 'Remove saved assignments',
     'Recon stays for staff only.'),
    (_lab('Recon', koth_mode=True), 'Remove saved assignments?', 'Remove saved assignments',
     'Recon stays for staff only.'),
    (None, 'Remove saved assignments?', 'Remove saved assignments',
     'If the catalog offers Recon again, it is open to everyone.'),
])
def test_removing_the_assignments_promises_no_more_than_it_does(lab, title, action, says):
    [row] = _access_rows([lab] if lab else [], [_assignment(1, 'Recon', 1)])
    question = _run('access', 'view.everyoneQuestion(input.row)', row=row)
    assert (question['title'], question['action']) == (title, action)
    assert says in question['text'] and 'The list of 1 chosen person is removed.' in question['text']


# A catalog with two labs of one name offers neither; the row stands once.
def test_a_repeated_lab_name_makes_one_row():
    assert [row['name'] for row in _access_rows([_lab('Twice'), _lab('Twice'), _lab('Once')])] == [
        'Twice', 'Once']


def test_the_access_table_is_filtered_by_lab_or_person():
    rows = _access_rows([_lab('Pivot'), _lab('Recon')], [_assignment(1, 'Recon', 1, 'Sam Sample')])

    def table(filter):
        return _run('access', 'view.accessTable(input.rows, input.filter)', rows=rows, filter=filter)

    assert 'Pivot' in table('') and 'Recon' in table('')
    assert 'Pivot' not in table('sam') and 'Recon' in table('sam')
    assert 'Pivot' in table('piv') and 'Recon' not in table('piv')
    assert 'No lab matches this filter.' in table('zzz')
    assert 'aria-label="change Pivot" aria-haspopup="dialog"' in table('')
    assert 'The catalog offers no labs.' in _run('access', 'view.accessTable([], "")')


def test_names_on_the_access_page_are_text():
    rows = _access_rows([_lab(HOSTILE)], [_assignment(1, HOSTILE, 1, HOSTILE)])
    _assert_text_only(_run('access', 'view.accessTable(input.rows, "")', rows=rows))
    _assert_text_only(_run('access', 'view.accessDialog(input.row, input.students)', row=rows[0],
                           students=[{'id': 1, 'login_id': HOSTILE, 'full_name': HOSTILE,
                                      'is_admin': False}]))


def test_the_change_dialog_lists_students_and_whoever_is_chosen():
    [row] = _access_rows([_lab('Recon')], [_assignment(1, 'Recon', 3, 'Kim Keeper')])
    markup = _run('access', 'view.accessDialog(input.row, input.students)', row=row, students=STUDENTS)
    assert markup.count('type="checkbox"') == 5  # four students, and the chosen staff account
    assert 'name="person-student3" checked' in markup and 'name="person-student1" >' in markup
    assert 'value="chosen" checked' in markup
    [open_row] = _access_rows([_lab('Recon')])
    markup = _run('access', 'view.accessDialog(input.row, input.students)', row=open_row,
                  students=STUDENTS)
    assert 'value="everyone" checked' in markup and 'person-student3' not in markup
    assert 'Everyone else stops seeing this lab. Running labs stay.' in markup


def test_the_change_dialog_says_since_when_somebody_is_chosen():
    [row] = _access_rows([_lab('Recon')], [_assignment(1, 'Recon', 1, 'Sam Sample')])
    markup = _run('access', 'view.accessDialog(input.row, input.students)', row=row, students=STUDENTS)
    assert markup.count('chosen Jan 1, 2027') == 1


def test_a_lab_for_staff_says_that_choosing_has_no_effect():
    [row] = _access_rows([_lab('Secret', admin_only=True)])
    markup = _run('access', 'view.accessDialog(input.row, input.students)', row=row, students=STUDENTS)
    assert 'has no effect' in markup
    # Nothing there may promise that somebody can or cannot launch it afterwards.
    assert '>everyone</label>' not in markup and 'stops seeing' not in markup


# The portal refuses a disabled account, so the list has to show which one it is.
def test_the_change_dialog_marks_disabled_accounts():
    [row] = _access_rows([_lab('Recon')], [_assignment(1, 'Recon', 1, 'Sam Sample')])
    students = [{**STUDENTS[0], 'disabled': True}, STUDENTS[1]]
    markup = _run('access', 'view.accessDialog(input.row, input.students)', row=row, students=students)
    assert markup.count(', disabled') == 1


@pytest.mark.parametrize('values, changes', [
    ({'open': 'chosen', 'person-student1': True, 'person-student2': True}, {'mode': 'nothing'}),
    ({'open': 'chosen', 'person-student1': True, 'person-student2': True, 'person-student5': True},
     {'mode': 'chosen', 'assigned': ['student1', 'student2', 'student5']}),
    ({'open': 'chosen', 'person-student1': False, 'person-student2': True, 'person-student5': True},
     {'mode': 'chosen', 'assigned': ['student2', 'student5']}),
    ({'open': 'everyone', 'person-student1': True}, {'mode': 'everyone'}),
    # Removing the last person would open the lab to everyone.
    ({'open': 'chosen'}, {'mode': 'nobody'}),
])
def test_what_a_change_of_access_sends(values, changes):
    [row] = _access_rows([_lab('Recon')], [_assignment(11, 'Recon', 1), _assignment(12, 'Recon', 2)])
    assert _run('access', 'view.accessChanges(input.row, input.values)', row=row, values=values) == changes


def test_an_open_lab_left_open_sends_nothing():
    [row] = _access_rows([_lab('Recon')])
    assert _run('access', 'view.accessChanges(input.row, input.values)', row=row,
                values={'open': 'everyone'}) == {'mode': 'nothing'}


# ---- Where labs run ----------------------------------------------------------

def _order_view(**values):
    data = {'success': True, 'orders': [], 'nodes': None, 'backends': [], 'catalog_errors': [],
            'catalog_notes': [], 'days': 7, 'counts': [], 'live': [], 'unsettled': [], 'events': [],
            **values}
    return _run('deploy_order', 'view.deployOrderView(input.data)', data=data)


def _tier(number, backend, state, uses=()):
    return {'tier': number, 'backend': backend, 'state': state, 'uses': list(uses)}


def test_where_labs_run_is_absent_without_a_deploy_order():
    assert _order_view() is None


def test_where_labs_run_shows_order_state_and_use():
    markup = _order_view(
        orders=[{'name': None, 'on_unavailable': 'next', 'tiers': [
            _tier(1, 'Proxmox', 'down', [{'unit': 'percent of the memory of the emptiest node',
                                          'used': None, 'limit': 80}]),
            _tier(2, 'Google Cloud', 'up', [{'unit': 'machines', 'used': 3, 'limit': 10}]),
            _tier(3, 'AWS', 'not checked yet')]}],
        backends=[{'backend': 'Proxmox', 'state': 'down', 'reason': 'no route to host',
                   'since': '2027-01-01T08:00:00-05:00'}])
    for text in ('Where labs run', 'Every lab without its own order', 'Proxmox', 'Google Cloud',
                 'unknown of 80 % of the memory', '3 of 10 machines', '<meter', 'no limit of its own',
                 'no route to host', 'since', 'the next one is used'):
        assert text in markup
    assert 'class="bad">down<' in markup and 'class="ok">up<' in markup


def test_a_lab_that_waits_for_its_first_place_says_so():
    order = {'name': 'Pivot Lab', 'on_unavailable': 'stop', 'tiers': [_tier(1, 'Proxmox', 'up')]}
    markup = _order_view(orders=[order])
    assert 'Pivot Lab' in markup and 'the lab waits for it' in markup


def test_labs_past_the_first_place_events_and_problems_are_listed_as_text():
    markup = _order_view(
        catalog_errors=[HOSTILE], catalog_notes=['tier 2 has no machine type'],
        live=[{'owner': HOSTILE, 'deployment_group': 'Lab', 'backend': 'aws', 'tier': 2,
               'replaced': True, 'machines': 3}],
        counts=[{'deployment_group': 'Lab', 'outcome': 'placed', 'backend': 'aws', 'count': 4}],
        events=[{'at': '2027-01-01T08:00:00-05:00', 'owner': 'student01', 'deployment_group': 'Lab',
                 'outcome': 'no_room', 'backend': None, 'tier': None, 'detail': HOSTILE,
                 'skipped': [{'tier': 1, 'backend': 'proxmox', 'state': 'full',
                              'reason': '84 of 80 percent'}]}])
    _assert_text_only(markup)
    for text in ('tier 2 has no machine type', 'replaced', 'went to a later place', 'no place had room',
                 'proxmox full: 84 of 80 percent', 'Last 7 days'):
        assert text in markup


# The launches whose outcome is not known are on the machines page, once.
def test_unsettled_launches_are_a_link_to_the_machines_page():
    markup = _order_view(unsettled=[{'vmid': 9001, 'backend': 'aws', 'owner': 'student01',
                                     'lab': 'Lab/vm', 'since': '2027-01-01T08:00:00-05:00'}])
    assert 'href="/machines"' in markup and 'not known for 1 machine.' in markup
    assert '9001' not in markup


# The portal answers with one entry per machine, not per launch.
def test_unsettled_machines_are_not_counted_as_launches():
    claim = {'backend': 'aws', 'owner': 'student01', 'lab': 'Lab/vm', 'since': '2027-01-01T08:00:00'}
    markup = _order_view(unsettled=[{**claim, 'vmid': number} for number in (9001, 9002, 9003)])
    assert 'not known for 3 machines.' in markup and '3 launches' not in markup


# ---- Loading -----------------------------------------------------------------

def test_a_page_that_cannot_load_says_why_and_offers_to_try_again():
    markup = _run('load_error', 'view.loadError(input.message)', message=HOSTILE)
    _assert_text_only(markup)
    assert 'data-action="retry"' in markup


# ---- When no answer comes ----------------------------------------------------

# "Unknown" once the portal answers again, "connection" as long as it does not.
def test_the_sentence_after_a_change_whose_answer_got_lost():
    def sentence(has_answered):
        return _run('load_error', 'view.unconfirmed(input.answered, "Check it.")', answered=has_answered)

    assert sentence(True) == ['The portal did not confirm the change. Check it.', 'warn']
    assert sentence(False) == [
        'The portal did not answer. The change may have been made. Check it.', 'connection']


def test_the_line_above_a_list_that_could_not_be_read_again():
    def line(error):
        return _run('load_error', 'view.staleList(input.error, new Date("2027-01-01T09:05:00"))',
                    error=error)

    lost = line({'message': 'x', 'lost': True})
    assert 'The portal did not answer. What you see was last seen at 09:05.' in lost
    assert '>connection<' in lost and 'data-action="retry"' in lost and 'class="bad"' not in lost
    # What the portal itself has said is the reason, and red.
    refused = line({'message': 'Only staff may see this.'})
    assert 'Only staff may see this. What you see was last seen at 09:05.' in refused
    assert 'class="bad">error<' in refused
