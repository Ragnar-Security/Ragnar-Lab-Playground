"""What the staff pages put on the screen: their views, run in Node.

A view takes what the portal answered and returns markup or the next request's
data. It touches no page and asks nothing, so Node can run it."""

import json
import shutil
import subprocess
from pathlib import Path

import pytest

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
      const view = await import({json.dumps((VIEWS / f'{module}.js').as_uri())});
      const input = {json.dumps(values)};
      const result = {call};
      process.stdout.write(JSON.stringify(
        result?.constructor?.name === 'Markup' ? String(result) : result ?? null));"""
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


# ---- Loading -----------------------------------------------------------------

def test_a_page_that_cannot_load_says_why_and_offers_to_try_again():
    markup = _run('load_error', 'view.loadError(input.message)', message=HOSTILE)
    _assert_text_only(markup)
    assert 'data-action="retry"' in markup
