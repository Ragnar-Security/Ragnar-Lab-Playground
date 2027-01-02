"""Roster tools print counts, not student identities, unless asked to.

Their output lands in terminals, CI logs and container logs that leave the
host. Logins and SIS user IDs appear only with --verbose, init_db's
container-startup import never prints them, and a database error cannot
carry a pre-auth key into a traceback.
"""

import csv
import subprocess
import sys
import traceback
from pathlib import Path

import pytest
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app import create_app
from app.models import KothGame, StudentWhitelist, User, db
from scripts import import_students, init_db, migrate_add_vlan

ROOT = Path(__file__).resolve().parent.parent
KEY = 'hskey-0123456789abcdef0123456789abcdef'
STUDENTS = [('100000001', 'alice'), ('100000002', 'bob')]


def _roster(path, keys=False):
    with path.open('w', newline='', encoding='utf-8') as handle:
        writer = csv.writer(handle)
        writer.writerow(['SIS User ID', 'SIS Login ID'] + (['headscale_key'] if keys else []))
        for sis_id, login in STUDENTS:
            writer.writerow([sis_id, login] + ([KEY] if keys else []))
    return path


def _identities(text):
    return [value for pair in STUDENTS for value in pair if value in text]


@pytest.mark.parametrize('tool', [import_students, migrate_add_vlan, init_db],
                         ids=['import', 'vlan-migration', 'initialize-db'])
def test_roster_maintenance_leaves_an_in_progress_koth_deployment_alone(
        app, tmp_path, monkeypatch, tool):
    with app.app_context():
        db.session.add(KothGame(name='test', deployment_group_name='arena',
                                entry_vlan_tag=550, internal_vlan_tag=600, status='deploying'))
        db.session.commit()

    def open_portal(**kwargs):
        return create_app(testing=True, test_config={
            'SQLALCHEMY_DATABASE_URI': app.config['SQLALCHEMY_DATABASE_URI'],
            'TESTING': False,
        }, **kwargs)

    monkeypatch.setattr(tool, 'create_app', open_portal)
    if tool is import_students:
        import_students.import_students_from_csv(str(_roster(tmp_path / 'roster.csv')))
    elif tool is init_db:
        monkeypatch.setenv('SEED_ADMIN_ACCOUNT', 'false')
        monkeypatch.delenv('SEED_TEST_STUDENT', raising=False)
        monkeypatch.setattr(init_db, 'import_student_whitelist', lambda: None)
        init_db.init_database()
    else:
        # The DDL is MySQL-specific; exercise the real factory against a live game in SQLite.
        monkeypatch.setattr(tool, 'migrate_vm_records_table', lambda: None)
        monkeypatch.setattr(tool, 'migrate_whitelist_table', lambda: None)
        monkeypatch.setattr(tool, 'migrate_users_table', lambda: None)
        migrate_add_vlan.migrate_database()

    with app.app_context():
        assert KothGame.query.one().status == 'deploying'


def test_import_students_keeps_canvas_metadata_with_a_utf8_bom(app, tmp_path, monkeypatch):
    monkeypatch.setattr(import_students, 'create_app', lambda **_: app)
    roster = tmp_path / 'canvas.csv'
    roster.write_text('Student,ID,SIS User ID,SIS Login ID,Section\n'
                      'Alice Example,765,100000001,alice,section-a\n', encoding='utf-8-sig')

    import_students.import_students_from_csv(str(roster))

    with app.app_context():
        student = StudentWhitelist.query.filter_by(login_id='alice').one()
        assert (student.full_name, student.student_id, student.section) == (
            'Alice Example', '765', 'section-a')


def test_import_students_reads_a_utf8_bom_roster_from_stdin(app, monkeypatch):
    from io import StringIO

    monkeypatch.setattr(import_students, 'create_app', lambda **_: app)
    monkeypatch.setattr(sys, 'stdin', StringIO('\ufeff"SIS User ID",SIS Login ID\n100000001,alice\n'))

    import_students.import_students_from_csv('-')

    with app.app_context():
        assert StudentWhitelist.query.filter_by(login_id='alice').one().sis_user_id == '100000001'


def test_import_students_prints_counts_only_by_default(app, tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(import_students, 'create_app', lambda **_: app)

    import_students.import_students_from_csv(str(_roster(tmp_path / 'roster.csv')))

    out = capsys.readouterr().out
    assert 'New imports: 2' in out
    assert _identities(out) == []


def test_import_students_lists_students_with_verbose(app, tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(import_students, 'create_app', lambda **_: app)

    import_students.import_students_from_csv(str(_roster(tmp_path / 'roster.csv')), verbose=True)

    assert _identities(capsys.readouterr().out) == ['100000001', 'alice', '100000002', 'bob']


def test_roster_reimport_warns_about_disabled_accounts_without_enabling_them(
        app, tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(import_students, 'create_app', lambda **_: app)
    with app.app_context():
        user = User(login_id='alice', disabled=True, entry_vlan_tag=100, internal_vlan_tag=200)
        user.set_password('placeholder')
        db.session.add(user)
        db.session.commit()
    roster = str(_roster(tmp_path / 'roster.csv'))

    import_students.import_students_from_csv(roster)

    out = capsys.readouterr().out
    assert '1 disabled account' in out
    assert _identities(out) == []

    import_students.import_students_from_csv(roster, verbose=True)

    out = capsys.readouterr().out
    assert 'alice has a disabled account' in out
    assert 'bob has a disabled account' not in out
    with app.app_context():
        assert User.query.filter_by(login_id='alice').one().disabled
        assert StudentWhitelist.query.filter_by(login_id='alice').one().sis_user_id == '100000001'


def _key_bearing_error(*_args, **_kwargs):
    raise IntegrityError('INSERT INTO student_whitelist ...', {'headscale_key': KEY},
                         Exception(f"Duplicate entry '{KEY}'"))


def _assert_credential_free(caught):
    error = caught.value
    rendered = ''.join(traceback.format_exception(type(error), error, error.__traceback__))
    assert KEY not in rendered
    assert error.__cause__ is None
    assert error.__context__ is None or error.__suppress_context__
    assert 'IntegrityError' in str(error)


def test_import_students_commit_error_carries_no_key(app, tmp_path, monkeypatch):
    monkeypatch.setattr(import_students, 'create_app', lambda **_: app)
    monkeypatch.setattr(Session, 'commit', _key_bearing_error)

    with pytest.raises(RuntimeError) as caught:
        import_students.import_students_from_csv(str(_roster(tmp_path / 'r.csv', keys=True)))

    _assert_credential_free(caught)
    with app.app_context():
        assert StudentWhitelist.query.count() == 0


def test_import_students_autoflush_error_carries_no_key(app, tmp_path, monkeypatch):
    monkeypatch.setattr(import_students, 'create_app', lambda **_: app)
    # The second row's lookup flushes the first row: that is where a
    # duplicate key would surface, before any commit.
    monkeypatch.setattr(Session, 'flush', _key_bearing_error)

    with pytest.raises(RuntimeError) as caught:
        import_students.import_students_from_csv(str(_roster(tmp_path / 'r.csv', keys=True)))

    _assert_credential_free(caught)


def test_import_students_reads_a_roster_from_stdin(app, tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(import_students, 'create_app', lambda **_: app)
    roster = _roster(tmp_path / 'roster.csv')
    with roster.open(encoding='utf-8') as handle:
        monkeypatch.setattr(sys, 'stdin', handle)
        import_students.import_students_from_csv('-')

    with app.app_context():
        assert StudentWhitelist.query.count() == 2


def test_init_db_import_never_prints_identities(app, tmp_path, capsys):
    with app.app_context():
        init_db.import_student_whitelist(str(_roster(tmp_path / 'merged.csv', keys=True)))

    out = capsys.readouterr().out
    assert 'Imported 2 students' in out
    assert _identities(out) == []
    assert KEY not in out


def _convert(tmp_path, *extra):
    yml = tmp_path / 'students.yml'
    yml.write_text('# 3 enrolled\n- "100000001"\n- "100000002"\n- "100000003"\n')
    canvas = tmp_path / 'export.csv'
    canvas.write_text('SIS User ID,SIS Login ID\n100000001,alice\n')
    return subprocess.run(
        [sys.executable, str(ROOT / 'scripts' / 'convert_canvas_roster.py'), str(yml),
         str(tmp_path / 'out.csv'), '--canvas', str(canvas), *extra],
        capture_output=True, text=True, check=False)


def test_convert_canvas_roster_counts_missing_ids_by_default(tmp_path):
    result = _convert(tmp_path)

    assert result.returncode != 0
    assert '2 of 3' in result.stderr
    assert '100000002' not in result.stdout + result.stderr
    assert '100000003' not in result.stdout + result.stderr
    assert not (tmp_path / 'out.csv').exists()


def test_convert_canvas_roster_lists_missing_ids_with_verbose(tmp_path):
    result = _convert(tmp_path, '--verbose')

    assert result.returncode != 0
    assert '100000002' in result.stderr and '100000003' in result.stderr


# ---- the integration suite's test student --------------------------------


def test_production_refuses_the_test_student_before_touching_the_database(monkeypatch):
    monkeypatch.setenv('FLASK_ENV', 'production')
    monkeypatch.setenv('SEED_TEST_STUDENT', '1')
    opened = []
    monkeypatch.setattr(init_db, 'create_app', lambda *a, **k: opened.append(True))

    with pytest.raises(init_db.AdminConfigurationError) as caught:
        init_db.init_database()

    assert 'SEED_TEST_STUDENT' in str(caught.value)
    assert opened == []


def test_create_test_student_refuses_in_production(app, monkeypatch):
    monkeypatch.setenv('SEED_TEST_STUDENT', '1')
    with app.app_context():
        monkeypatch.setenv('FLASK_ENV', 'production')
        with pytest.raises(init_db.AdminConfigurationError):
            init_db.create_test_student()
        assert User.query.count() == 0


def test_development_still_seeds_the_test_student(app, monkeypatch):
    monkeypatch.setenv('SEED_TEST_STUDENT', '1')
    monkeypatch.setenv('FLASK_ENV', 'development')
    with app.app_context():
        init_db.create_test_student()
        assert User.query.filter_by(login_id='teststudent').count() == 1


# ---- a failed write followed by a failed rollback --------------------------


def _key_bearing_rollback_failure(*_args, **_kwargs):
    from sqlalchemy.exc import PendingRollbackError
    raise PendingRollbackError(f"Can't reconnect until invalid transaction is rolled back. "
                               f"Original exception was: Duplicate entry '{KEY}'")


def _assert_nothing_chained_holds_the_key(error):
    seen = []
    while error is not None and error not in seen:
        seen.append(error)
        error = error.__cause__ or error.__context__
    rendered = ''.join(str(item) + ''.join(traceback.format_exception(
        type(item), item, item.__traceback__)) for item in seen)
    assert KEY not in rendered


def test_import_students_rollback_failure_carries_no_key(app, tmp_path, monkeypatch):
    monkeypatch.setattr(import_students, 'create_app', lambda **_: app)
    monkeypatch.setattr(Session, 'commit', _key_bearing_error)
    monkeypatch.setattr(Session, 'rollback', _key_bearing_rollback_failure)

    with pytest.raises(RuntimeError) as caught:
        import_students.import_students_from_csv(str(_roster(tmp_path / 'r.csv', keys=True)))

    _assert_nothing_chained_holds_the_key(caught.value)
    assert 'IntegrityError' in str(caught.value)
    assert 'PendingRollbackError' in str(caught.value)


def test_init_db_rollback_failure_carries_no_key(app, tmp_path, monkeypatch):
    monkeypatch.setattr(Session, 'commit', _key_bearing_error)
    monkeypatch.setattr(Session, 'rollback', _key_bearing_rollback_failure)

    with app.app_context():
        with pytest.raises(RuntimeError) as caught:
            init_db.import_student_whitelist(str(_roster(tmp_path / 'merged.csv', keys=True)))

    _assert_nothing_chained_holds_the_key(caught.value)
    assert 'IntegrityError' in str(caught.value)
    assert 'PendingRollbackError' in str(caught.value)
