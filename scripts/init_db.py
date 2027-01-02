"""
Database initialization script for Proxmox VM Automation
Creates all necessary tables if they don't exist and initializes admin account
"""

import time
import os
import sys
from typing import Optional

# Add parent directory to path so we can import app
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app import create_app, db
from app import production_policy
from app.config import is_production
from app.models import (
    LabJob, LabJobStep, LabTerminal, LabTerminalHide, LabTerminalLine, StudentWhitelist, User)
from app.vlan_allocator import (
    VlanPoolExhausted, accounts_without_pair, check_vlan_layout_record,
    choose_student_pairs, vlan_layout,
)
from app.template_manager import TemplateConfigError
from sqlalchemy import UniqueConstraint, inspect, text
from sqlalchemy.exc import SQLAlchemyError


class AdminConfigurationError(RuntimeError):
    """Raised when privileged account seeding would use unsafe configuration."""


class SchemaOutOfDate(RuntimeError):
    """The database lacks columns or tables that this version reads."""


def _columns_of(model):
    return tuple(model.__table__.columns.keys())


def _indexes_of(model):
    table = model.__table__
    unique = [found.name for found in table.constraints if isinstance(found, UniqueConstraint)]
    return tuple(sorted(unique + [index.name for index in table.indexes]))


_LAB_TABLES = (LabTerminal, LabTerminalLine, LabTerminalHide, LabJob, LabJobStep)

# What a migration adds to tables of an earlier release, newest last. Every
# request reads these tables, so without one of the columns nothing works.
# create_all() makes missing tables and never changes an existing one.
MIGRATIONS = (
    ('migrate_db.py', {
        'vm_records': ('created_by_user_id',), 'users': ('headscale_key',),
        'student_whitelist': ('headscale_key',)}),
    ('migrate_add_staff_managed.py', {'vm_records': ('staff_managed',)}),
    ('migrate_add_vm_lab_network.py', {
        'vm_records': ('lab_address', 'start_wave', 'ready_check'),
        'lab_network_activation': ()}),
    ('migrate_add_deploy_order.py', {
        'vm_records': ('deploy_tier', 'replaced_at'),
        'backend_health': (), 'deploy_order_events': (), 'launch_claims': ()}),
    ('migrate_add_lab_jobs.py', {
        'vm_records': ('networks', 'address_hidden', 'catalog_name'),
        **{model.__tablename__: _columns_of(model) for model in _LAB_TABLES}}),
)
# Without one of these, requests work but mean something else: the same launch
# could be made twice.
INDEXES = {'migrate_add_lab_jobs.py': {
    model.__tablename__: _indexes_of(model) for model in _LAB_TABLES}}


def database_error_classes(error):
    """'IntegrityError (DuplicateKey)': a database error's class and its
    driver error's class. Never the message, which can quote the failed
    statement's parameters, the students' pre-auth keys among them."""
    orig = type(getattr(error, 'orig', None) or error).__name__
    return f"{type(error).__name__} ({orig})"


def discard_failed_session():
    """Roll back and close the session after a failed write.

    Closing it here leaves app-context teardown nothing to fail on. Returns
    '' or a class-only description of what failed here. The errors are
    dropped, not chained: a failed rollback's message and context repeat the
    failed write and its parameters. Call this outside the `except` block
    that caught the write's error, so nothing raised later inherits it as
    context either.
    """
    problems = ''
    for step, action in (('rollback', db.session.rollback),
                         ('closing the session', db.session.remove)):
        try:
            action()
        except Exception as error:
            problems += f"; the {step} then failed with {database_error_classes(error)}"
    # A close that failed leaves the session registered; teardown would try
    # it again and raise outside this boundary.
    db.session.registry.clear()
    return problems


def _refuse_test_student_in_production():
    """The test student has a published password. Production refuses the flag
    that seeds it, before anything touches the database."""
    if os.getenv('SEED_TEST_STUDENT') == '1' and is_production():
        raise AdminConfigurationError(
            'Refusing SEED_TEST_STUDENT=1 in production: it seeds an account with a '
            'published password. Remove the setting. An account it created earlier '
            'stays until an admin disables it (docs/PRODUCTION_DEPLOYMENT.md).'
        )



def init_database():
    """Initialize the database by creating all tables with retries"""
    _refuse_test_student_in_production()
    max_retries = 30
    retry_count = 0
    
    while retry_count < max_retries:
        try:
            app = create_app()
            with app.app_context():
                # Create all tables
                db.create_all()
                print("✓ Database initialized successfully")
                
                missing = verify_schema()
                if missing:
                    raise SchemaOutOfDate(missing)

                # Create admin account if it doesn't exist
                create_admin_account()
                
                # The import stores VLAN pairs, and startup refuses pairs
                # without a record of the layout they were numbered under.
                check_vlan_layout_record()

                # Import students from CSV into whitelist
                import_student_whitelist()

                # The integration suite signs in as a seeded student. Production
                # must not carry that account, so the test compose file asks for
                # it and nothing else does.
                if os.getenv('SEED_TEST_STUDENT') == '1':
                    create_test_student()

                return
        except (AdminConfigurationError, SchemaOutOfDate, TemplateConfigError, ValueError):
            # Configuration errors (validate_config, SESSION_COOKIE_SAMESITE,
            # the catalog, the admin password) and a migration that has not run
            # never fix themselves; retrying them would report a misconfigured
            # .env as "Database not ready".
            raise
        except Exception as e:
            retry_count += 1
            if retry_count < max_retries:
                print(
                    f"Database not ready, retrying "
                    f"({retry_count}/{max_retries}): {e}"
                )
                time.sleep(1)
            else:
                print(
                    f"Failed to initialize database after {max_retries} "
                    f"attempts: {e}"
                )
                raise


def _index_names(inspector, table):
    found = inspector.get_indexes(table) + inspector.get_unique_constraints(table)
    return {index['name'] for index in found}


def verify_schema():
    """Compare the database with MIGRATIONS and say what is missing.

    Returns a message for the operator, which names the migrations to run, or
    '' when nothing is missing."""
    inspector = inspect(db.engine)
    columns = {table: {column['name'] for column in inspector.get_columns(table)}
               for table in inspector.get_table_names()}
    problems = []
    for migration, needed in MIGRATIONS:
        missing = [f'the {table} table' for table in needed if table not in columns]
        missing += [f'{table}.{name}' for table, names in needed.items() if table in columns
                    for name in names if name not in columns[table]]
        missing += [f'the index {name} of {table}'
                    for table, names in INDEXES.get(migration, {}).items() if table in columns
                    for name in names if name not in _index_names(inspector, table)]
        if missing:
            problems.append(
                f"{', '.join(missing)}\n   Run migration: docker compose run --rm "
                f"vm-automation python scripts/{migration}")
    if problems:
        message = ("The portal was not started, because the database is from an earlier "
                   "version. Missing:\n" + '\n'.join(f' - {problem}' for problem in problems)
                   + "\nRun what is named above in this order, then start the portal again.")
        print(f"⚠️  {message}")
        return message
    print("✓ Schema verified")

    # Migration: vm_name used to be UNIQUE, which blocked re-launching a lab
    # after a previous run left a (soft-deleted or otherwise stale) row behind.
    # Drop the unique constraint if present and replace with a plain index.
    try:
        indexes = inspector.get_indexes('vm_records')
        vm_name_idx = next((i for i in indexes if i.get('column_names') == ['vm_name']), None)
        if vm_name_idx and vm_name_idx.get('unique'):
            idx_name = vm_name_idx['name']
            print(f"  Migrating: dropping UNIQUE index {idx_name} on vm_records.vm_name")
            with db.engine.begin() as conn:
                conn.execute(text(f"ALTER TABLE vm_records DROP INDEX {idx_name}"))
                conn.execute(text(f"CREATE INDEX {idx_name} ON vm_records (vm_name)"))
            print("✓ Schema migrated: vm_records.vm_name is no longer UNIQUE")
        else:
            print("✓ Schema verified: vm_records.vm_name index is non-unique")
    except Exception as mig_err:
        print(f"⚠️  Could not migrate vm_records.vm_name uniqueness: {mig_err}")
    return ''


def create_admin_account():
    """
    Create default admin account if it doesn't exist
    Also creates accounts for additional admin users listed in ADMIN_USERS
    """
    # Compose passes an empty value for a setting that is not in .env.
    admin_login = (os.getenv('ADMIN_LOGIN_ID') or '').strip() or 'admin'
    configured_password = os.getenv('ADMIN_PASSWORD')

    seed = production_policy.seed_admin_account(os.getenv('SEED_ADMIN_ACCOUNT'))
    if seed is None:
        raise AdminConfigurationError(
            'SEED_ADMIN_ACCOUNT must be true or false.'
        )

    # Existing accounts are not modified here, including when seeding is off:
    # retiring an unused generic account is an operator action (PUT
    # /admin/students/<id> with {"disabled": true}), not something a restart
    # may do. The password guard below only prevents a production bootstrap
    # from creating a privileged account with a password that is absent or
    # copied from one of the historical examples; with seeding off nothing is
    # created, so there is no password to vet.
    existing_admin = User.query.filter_by(login_id=admin_login).first()
    if seed and not existing_admin and is_production():
        problem = production_policy.admin_password_problem(configured_password)
        if problem:
            raise AdminConfigurationError(
                f'Refusing to seed a production admin: ADMIN_PASSWORD {problem}.'
            )

    admin_password = configured_password or 'admin123'

    if not seed:
        print("✓ Default admin seeding disabled (SEED_ADMIN_ACCOUNT=false)")
    elif not existing_admin:
        admin = User(
            login_id=admin_login,
            is_admin=True
        )
        admin.set_password(admin_password)
        
        db.session.add(admin)
        db.session.commit()
        
        print(f"✓ Admin account created: {admin_login}")
        print("  The configured password will not be printed.")
    else:
        print(f"✓ Admin account '{admin_login}' already exists")
    
    # Create additional admin accounts from ADMIN_USERS list
    admin_users = os.getenv('ADMIN_USERS', '').strip()
    if admin_users:
        admin_list = [u.strip() for u in admin_users.split(',') if u.strip()]
        
        for admin_id in admin_list:
            existing = User.query.filter_by(login_id=admin_id).first()
            
            if existing:
                # Update existing user to admin if not already
                if not existing.is_admin:
                    existing.is_admin = True
                    db.session.commit()
                    print(f"✓ Promoted '{admin_id}' to admin")
                else:
                    print(f"✓ Admin user '{admin_id}' already exists")
            else:
                print(f"  Note: Admin user '{admin_id}' not registered yet (will be admin upon registration)")



def create_test_student():
    """
    Seed the student account that the integration suite signs in as.

    Call this ONLY when SEED_TEST_STUDENT is "1". A live whitelist must hold
    the real roster and nothing else. The account carries a known password, so
    a copy in production would be a way in.
    """
    if os.getenv('SEED_TEST_STUDENT') != '1':
        print("✓ Test student not requested; skipping")
        return
    _refuse_test_student_in_production()

    test_login = os.getenv('TEST_STUDENT_LOGIN_ID', 'teststudent')
    test_password = os.getenv('TEST_STUDENT_PASSWORD', 'test123')

    if User.query.filter_by(login_id=test_login).first():
        print(f"✓ Test student account '{test_login}' already exists")
        return

    if not StudentWhitelist.query.filter_by(login_id=test_login).first():
        db.session.add(StudentWhitelist(login_id=test_login))

    student = User(login_id=test_login, is_admin=False)
    student.set_password(test_password)
    db.session.add(student)
    db.session.commit()
    print(f"✓ Test student account created: {test_login}")



def import_student_whitelist(csv_path: Optional[str] = None) -> None:
    """
    Import students from students_merged.csv when the whitelist is empty.
    Without `csv_path`, look in ./data/ for local use or /app/data/ for Docker.

    Students are numbered in file order with the per-student pairs of
    VLAN_BANDS (entry.first+k / internal.first+k), leaving out every pair in
    use. A registered account on the roster keeps its own pair
    (choose_student_pairs). A file with more students than pairs remain raises
    ValueError before any row is added.
    """
    import csv

    existing_count = StudentWhitelist.query.count()
    if existing_count > 0:
        print(f"✓ Student whitelist already populated ({existing_count} entries)")
        return

    if csv_path is None:
        data_dir = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), 'data')

        possible_paths = [
            os.path.join(data_dir, 'students_merged.csv'),
            '/app/data/students_merged.csv',
        ]

        for path in possible_paths:
            if os.path.exists(path):
                csv_path = path
                break

    if not csv_path:
        print("⚠️  No students_merged.csv file found. The student whitelist is empty.")
        return

    new_rows = []
    seen = set()
    with open(csv_path, 'r', encoding='utf-8') as csvfile:
        for row in csv.DictReader(csvfile):
            login_id = row.get('SIS Login ID', '').strip().lower()
            if not login_id or login_id in seen:
                continue
            seen.add(login_id)
            new_rows.append((login_id, row))

    logins = [login_id for login_id, _row in new_rows]
    try:
        pairs = choose_student_pairs(logins, User)
    except VlanPoolExhausted:
        raise ValueError(
            f"{csv_path} has {len(new_rows)} students; the per-student VLAN pool "
            f"holds {vlan_layout().roster_max}, less the pairs that other accounts, groups "
            "and KOTH games hold"
        ) from None
    incomplete = accounts_without_pair(logins)
    if incomplete:
        # Not a reason to keep the portal down; the changeover refuses it first.
        print(f"⚠️  {len(incomplete)} account(s) on the roster have no VLAN pair, so the "
              "Headscale policy cannot be rendered. Run scripts/migrate_add_vlan.py.")

    for (login_id, row), (entry_vlan, internal_vlan) in zip(new_rows, pairs):
        sis_user_id = row.get('SIS User ID', '').strip()
        full_name = row.get('Student', '').strip() if 'Student' in row else None
        headscale_key = row.get('headscale_key', '').strip()

        student = StudentWhitelist(
            login_id=login_id,
            sis_user_id=sis_user_id,
            full_name=full_name,
            entry_vlan_tag=entry_vlan,
            internal_vlan_tag=internal_vlan,
            headscale_key=headscale_key or None,
        )
        db.session.add(student)

    failure = None
    try:
        db.session.commit()
    except SQLAlchemyError as error:
        failure = database_error_classes(error)
    if failure is not None:
        # The driver's message lists the bound parameters, the students'
        # pre-auth keys among them: report error classes only. Raised outside
        # the handler, so not even the context holds the original.
        failure += discard_failed_session()
        raise RuntimeError(
            f"Importing {len(new_rows)} students from {csv_path} failed with "
            f"{failure}; the whitelist was left empty. "
            "Parameters are not shown because they hold pre-auth keys.")
    # Counts only: this runs at every container start, and container logs
    # leave the host. Student logins are never printed here.
    with_keys = sum(1 for _login, row in new_rows if row.get('headscale_key', '').strip())
    print(f"✓ Imported {len(new_rows)} students into whitelist from {csv_path} "
          f"({with_keys} with a headscale key)")
    if pairs:
        entries, internals = zip(*pairs)
        print(f"  VLAN range: entry {min(entries)}-{max(entries)}, "
              f"internal {min(internals)}-{max(internals)}")



if __name__ == '__main__':
    try:
        init_database()
    except SchemaOutOfDate:
        # verify_schema() has printed the message; a traceback would bury it.
        sys.exit(1)

