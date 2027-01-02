"""Per-student VLAN numbering in the seed, the importer and the migration."""

import re
from unittest.mock import patch

import pytest
from sqlalchemy import text

from app import create_app
from app.models import db, KothGame, StudentGroup, StudentWhitelist, User
from app.vlan_allocator import VlanPoolExhausted, check_stored_vlan_tags
from scripts import import_students, init_db, migrate_add_vlan
from scripts.init_db import import_student_whitelist


def _roster(path, count, start=0):
    rows = ''.join(f'{9000 + n},s{n:03d},Student {n}\n' for n in range(start, start + count))
    path.write_text('SIS User ID,SIS Login ID,Student\n' + rows)
    return str(path)


def test_whitelist_seed_numbers_students_in_file_order(app, tmp_path):
    with app.app_context():
        import_student_whitelist(_roster(tmp_path / 'r.csv', 3))
        rows = StudentWhitelist.query.order_by(StudentWhitelist.entry_vlan_tag).all()
        assert [(r.login_id, r.entry_vlan_tag, r.internal_vlan_tag) for r in rows] == [
            ('s000', 100, 200), ('s001', 101, 201), ('s002', 102, 202)]


def test_whitelist_seed_refuses_a_roster_larger_than_the_pool(app, tmp_path):
    with app.app_context():
        with pytest.raises(ValueError, match='101'):
            import_student_whitelist(_roster(tmp_path / 'r.csv', 101))
        db.session.rollback()
        assert StudentWhitelist.query.count() == 0


SENTINEL_KEY = 'hskey-SENTINEL-0123456789abcdef'


# Catches a failed seed insert printing the bound pre-auth keys: the raw
# driver error lists every parameter, and the portal prints it to its log.
def test_a_failed_whitelist_seed_never_shows_the_keys(app, tmp_path, monkeypatch, capsys, caplog):
    import logging
    import traceback
    path = tmp_path / 'r.csv'
    path.write_text('SIS User ID,SIS Login ID,Student,headscale_key\n'
                    f'9000,s000,Student 0,{SENTINEL_KEY}\n9001,s001,Student 1,{SENTINEL_KEY}-2\n')
    # Two students on one pair: the unique VLAN columns refuse the insert.
    monkeypatch.setattr('app.vlan_allocator.user_pair_for_index', lambda k: (100, 200))
    caplog.set_level(logging.DEBUG)
    with app.app_context():
        with pytest.raises(RuntimeError) as raised:
            import_student_whitelist(str(path))
        assert StudentWhitelist.query.count() == 0
    error = raised.value
    assert error.__cause__ is None
    assert error.__context__ is None or error.__suppress_context__
    shown = ''.join(traceback.format_exception(error)) + capsys.readouterr().out + caplog.text
    assert 'IntegrityError' in shown
    assert SENTINEL_KEY not in shown


# Catches the portal's engines printing bound parameters (pre-auth keys,
# password hashes) in any database error.
def test_the_portal_engines_hide_bound_parameters():
    from app.config import DevelopmentConfig, ProductionConfig
    assert ProductionConfig.SQLALCHEMY_ENGINE_OPTIONS['hide_parameters'] is True
    assert DevelopmentConfig.SQLALCHEMY_ENGINE_OPTIONS['hide_parameters'] is True


def _seed_whitelist(app, count):
    with app.app_context():
        for i in range(count):
            db.session.add(StudentWhitelist(login_id=f'old{i}', entry_vlan_tag=100 + i,
                                            internal_vlan_tag=200 + i))
        db.session.commit()


def test_import_students_persists_the_last_pair(app, tmp_path, monkeypatch):
    monkeypatch.setattr(import_students, 'create_app', lambda **_: app)
    _seed_whitelist(app, 99)  # 100/200 .. 198/298
    import_students.import_students_from_csv(_roster(tmp_path / 'one.csv', 1, start=500))
    with app.app_context():
        last = StudentWhitelist.query.filter_by(login_id='s500').one()
        assert (last.entry_vlan_tag, last.internal_vlan_tag) == (199, 299)
        assert StudentWhitelist.query.count() == 100


def test_import_students_refuses_an_overflow_atomically(app, tmp_path, monkeypatch):
    monkeypatch.setattr(import_students, 'create_app', lambda **_: app)
    _seed_whitelist(app, 99)
    with pytest.raises(SystemExit):
        import_students.import_students_from_csv(_roster(tmp_path / 'two.csv', 2, start=600))
    with app.app_context():
        assert StudentWhitelist.query.count() == 99
        assert StudentWhitelist.query.filter_by(login_id='s600').first() is None


def _row(model, login, entry, internal):
    row = model(login_id=login, entry_vlan_tag=entry, internal_vlan_tag=internal)
    if model is User:
        row.set_password('x')
    return row


def _pairs(model=StudentWhitelist):
    return {row.login_id: (row.entry_vlan_tag, row.internal_vlan_tag)
            for row in model.query.all()}


# Catches a term changeover giving a new student the networks of an
# administrator who stays: the student could reach their labs over the VPN,
# and the student's own registration failed on the unique VLAN columns.
def test_a_new_roster_leaves_out_the_networks_of_accounts_that_stay(app, tmp_path):
    with app.app_context():
        db.session.add_all([_row(User, 'keeper', 101, 201), _row(User, 's003', 100, 200),
                            _row(User, 'operator', None, None)])
        db.session.commit()
        import_student_whitelist(_roster(tmp_path / 'r.csv', 4))
        assert _pairs() == {'s000': (102, 202), 's001': (103, 203), 's002': (104, 204),
                            's003': (100, 200)}  # An account on the roster keeps its own.
    for number in (0, 1):
        answer = app.test_client().post('/auth/register', json={
            'login_id': f's{number:03d}', 'sis_user_id': str(9000 + number),
            'password': 'Correct-Horse-9'}).get_json()
        assert answer['success'] is True, answer
    with app.app_context():
        assert _pairs(User)['s001'] == (103, 203)


# Catches the last students of a full roster getting no networks, or those of
# an account that stays, instead of a refusal.
def test_a_roster_that_fits_only_without_the_accounts_that_stay_is_refused(app, tmp_path):
    with app.app_context():
        db.session.add(_row(User, 'keeper', 150, 250))
        db.session.commit()
        with pytest.raises(ValueError, match='less the pairs that other accounts'):
            import_student_whitelist(_roster(tmp_path / 'r.csv', 100))
        db.session.rollback()
        assert StudentWhitelist.query.count() == 0
        import_student_whitelist(_roster(tmp_path / 'r.csv', 99))
        assert StudentWhitelist.query.count() == 99


def test_import_students_leaves_out_the_networks_of_other_accounts(app, tmp_path, monkeypatch):
    monkeypatch.setattr(import_students, 'create_app', lambda **_: app)
    _seed_whitelist(app, 2)  # 100/200 and 101/201
    with app.app_context():
        db.session.add_all([_row(User, 'keeper', 102, 202), _row(User, 's501', 110, 210)])
        db.session.commit()
    import_students.import_students_from_csv(_roster(tmp_path / 'three.csv', 3, start=500))
    with app.app_context():
        pairs = _pairs()
        assert (pairs['s500'], pairs['s501'], pairs['s502']) == (
            (103, 203), (110, 210), (104, 204))


def _seed(app, path, monkeypatch):
    import_student_whitelist(path)


def _import(app, path, monkeypatch):
    monkeypatch.setattr(import_students, 'create_app', lambda **_: app)
    import_students.import_students_from_csv(path)


NUMBERERS = pytest.mark.parametrize('number', [_seed, _import], ids=['seed', 'importer'])


# Catches a student getting a network that a group or a KOTH game holds by an
# explicit assignment outside its own band.
@NUMBERERS
def test_a_roster_leaves_out_the_networks_of_groups_and_games(
        app, tmp_path, monkeypatch, number):
    with app.app_context():
        db.session.add_all([
            _row(User, 'keeper', 100, 200),
            StudentGroup(name='g', display_name='G', entry_vlan_tag=101, internal_vlan_tag=401),
            KothGame(name='k', deployment_group_name='arena', entry_vlan_tag=352,
                     internal_vlan_tag=202, status='draft'),
            KothGame(name='over', deployment_group_name='arena', entry_vlan_tag=103,
                     internal_vlan_tag=203, status='ended')])
        db.session.commit()
        number(app, _roster(tmp_path / 'r.csv', 1), monkeypatch)
        assert _pairs() == {'s000': (103, 203)}


# Catches one account with the last pair making the pool look full.
@NUMBERERS
def test_an_account_with_the_last_pair_leaves_the_others_free(
        app, tmp_path, monkeypatch, number):
    with app.app_context():
        db.session.add(_row(User, 's000', 199, 299))
        db.session.commit()
        number(app, _roster(tmp_path / 'r.csv', 2), monkeypatch)
        assert _pairs() == {'s000': (199, 299), 's001': (100, 200)}


# Catches a roster login whose account has no networks: the policy export
# reads the account and fails, after the roster is already in.
@pytest.mark.parametrize('listed', [False, True], ids=['new', 'already listed'])
@pytest.mark.parametrize('pair', [(None, None), (150, None), (None, 250)])
def test_import_students_refuses_an_account_without_a_pair(
        app, tmp_path, monkeypatch, pair, listed):
    with app.app_context():
        db.session.add(_row(User, 's001', *pair))
        if listed:
            db.session.add(_row(StudentWhitelist, 's001', 101, 201))
        db.session.commit()
    with pytest.raises(SystemExit, match='without a VLAN pair.*migrate_add_vlan.py'):
        _import(app, _roster(tmp_path / 'r.csv', 2), monkeypatch)
    with app.app_context():
        assert _pairs() == ({'s001': (101, 201)} if listed else {})


ASSIGNERS = [(StudentWhitelist, 'assign_vlans_to_whitelist'), (User, 'assign_vlans_to_users')]


@pytest.mark.parametrize('model, assign', ASSIGNERS)
def test_migrate_add_vlan_numbers_the_last_free_pair(app, model, assign):
    with app.app_context():
        rows = [_row(model, f'n{i}', 100 + i, 200 + i) for i in range(99)]
        late = _row(model, 'late', None, None)
        db.session.add_all(rows + [late])
        db.session.commit()
        getattr(migrate_add_vlan, assign)([late])
        db.session.expire_all()
        late = model.query.filter_by(login_id='late').one()
        assert (late.entry_vlan_tag, late.internal_vlan_tag) == (199, 299)


# Catches the migration committing a partial numbering and leaving the rest unnumbered.
@pytest.mark.parametrize('model, assign', ASSIGNERS)
def test_migrate_add_vlan_refuses_more_records_than_free_pairs_atomically(app, model, assign):
    with app.app_context():
        rows = [_row(model, f'n{i}', None, None) for i in range(101)]
        db.session.add_all(rows)
        db.session.commit()
        with pytest.raises(VlanPoolExhausted):
            getattr(migrate_add_vlan, assign)(rows)
        db.session.rollback()
        assert model.query.filter(model.entry_vlan_tag.isnot(None)).count() == 0


# Catches one login ending up with two different pairs across the two tables.
@pytest.mark.parametrize('model, other, assign', [
    (User, StudentWhitelist, 'assign_vlans_to_users'),
    (StudentWhitelist, User, 'assign_vlans_to_whitelist')])
def test_migrate_add_vlan_reuses_the_matching_logins_pair(app, model, other, assign):
    with app.app_context():
        db.session.add(_row(other, 'alice', 105, 205))
        target = _row(model, 'alice', None, None)
        db.session.add(target)
        db.session.commit()
        getattr(migrate_add_vlan, assign)([target])
        db.session.expire_all()
        row = model.query.filter_by(login_id='alice').one()
        assert (row.entry_vlan_tag, row.internal_vlan_tag) == (105, 205)


# Catches a pair that is free in its own table but held by another student,
# a group or a live KOTH game.
@pytest.mark.parametrize('model, assign', ASSIGNERS)
def test_migrate_add_vlan_skips_tags_held_in_other_tables(app, model, assign):
    other = User if model is StudentWhitelist else StudentWhitelist
    with app.app_context():
        db.session.add_all([
            _row(other, 'carol', 100, 200),
            StudentGroup(name='g', display_name='G', entry_vlan_tag=101, internal_vlan_tag=401),
            KothGame(name='k', deployment_group_name='arena', entry_vlan_tag=352,
                     internal_vlan_tag=202, status='draft'),
        ])
        target = _row(model, 'dave', None, None)
        db.session.add(target)
        db.session.commit()
        getattr(migrate_add_vlan, assign)([target])
        db.session.expire_all()
        row = model.query.filter_by(login_id='dave').one()
        assert (row.entry_vlan_tag, row.internal_vlan_tag) == (103, 203)


# Catches the migration taking a pair another table holds once the pool is full.
@pytest.mark.parametrize('model, assign', ASSIGNERS)
def test_migrate_add_vlan_refuses_when_no_globally_safe_pair_exists(app, model, assign):
    other = User if model is StudentWhitelist else StudentWhitelist
    with app.app_context():
        db.session.add_all([_row(other, f'w{i}', 100 + i, 200 + i) for i in range(99)])
        db.session.add(StudentGroup(name='g', display_name='G',
                                    entry_vlan_tag=199, internal_vlan_tag=401))
        target = _row(model, 'late', None, None)
        db.session.add(target)
        db.session.commit()
        with pytest.raises(VlanPoolExhausted):
            getattr(migrate_add_vlan, assign)([target])
        db.session.rollback()
        assert model.query.filter_by(login_id='late').one().entry_vlan_tag is None


# Catches the repair that the importer and the changeover ask for passing over
# a record with only one of its two networks.
@pytest.mark.parametrize('model', [User, StudentWhitelist])
@pytest.mark.parametrize('pair', [(150, None), (None, 250)])
def test_migrate_add_vlan_completes_a_half_pair(app, model, pair):
    with app.app_context():
        db.session.add_all([_row(model, 'half', *pair), _row(model, 'whole', 100, 200)])
        db.session.commit()
        migrate = (migrate_add_vlan.migrate_users_table if model is User
                   else migrate_add_vlan.migrate_whitelist_table)
        with patch.object(migrate_add_vlan, 'text', _sqlite_columns):
            migrate()
        assert _pairs(model) == {'half': (101, 201), 'whole': (100, 200)}


def _sqlite_columns(statement):
    """The migration's look into information_schema, for SQLite."""
    table, column = re.findall(r"_name='(\w+)'", statement)
    return text(f"SELECT name FROM pragma_table_info('{table}') WHERE name='{column}'")


def test_a_site_whose_roster_is_there_at_first_start_can_start(tmp_path, monkeypatch):
    """The import stores pairs, and the server that starts next refuses pairs
    whose layout nobody recorded."""
    def open_portal(**kwargs):
        return create_app(testing=True, test_config={
            'SQLALCHEMY_DATABASE_URI': f"sqlite:///{tmp_path / 'portal.db'}",
            'TESTING': False,
        }, **kwargs)

    monkeypatch.setenv('SEED_ADMIN_ACCOUNT', 'false')
    monkeypatch.delenv('SEED_TEST_STUDENT', raising=False)
    monkeypatch.setattr(init_db, 'create_app', open_portal)
    monkeypatch.setattr(init_db, 'import_student_whitelist',
                        lambda: import_student_whitelist(_roster(tmp_path / 'r.csv', 3)))

    init_db.init_database()

    with open_portal(start_background_tasks=False).app_context():
        assert StudentWhitelist.query.count() == 3
        check_stored_vlan_tags()  # The server's startup check, which testing=True skips.
