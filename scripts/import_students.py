"""
Import students from Canvas CSV or students.csv into the whitelist table

Supports two CSV formats:
  1. Full Canvas CSV: columns include Student, ID, SIS User ID, SIS Login ID, Section, ...
  2. Simplified students.csv: columns are SIS User ID, SIS Login ID

Prints counts only. Logins and SIS user IDs are printed per student only with
--verbose, because this output often ends up in logs that leave the host.
"""

import argparse
import csv
import sys
import os
from contextlib import nullcontext
from itertools import chain

# Add parent directory to path so we can import app
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app import create_app
from app.models import db, StudentWhitelist, User
from app.vlan_allocator import VlanPoolExhausted, accounts_without_pair, choose_student_pairs
from scripts.init_db import database_error_classes, discard_failed_session
from sqlalchemy.exc import SQLAlchemyError


def _open_roster(csv_path):
    """The roster file, or standard input for '-' (so a container can read a
    roster that is never copied onto its filesystem)."""
    if csv_path == '-':
        first_line = sys.stdin.readline().removeprefix('\ufeff')
        return nullcontext(chain((first_line,), sys.stdin))
    return open(csv_path, 'r', encoding='utf-8-sig', newline='')


def import_students_from_csv(csv_path, verbose=False):
    """
    Import students from Canvas CSV export or simplified students.csv

    Args:
        csv_path (str): Path to the CSV file, or '-' for standard input
        verbose (bool): Print each student's login and SIS user ID
    """
    app = create_app(start_background_tasks=False)

    with app.app_context():
        # Ensure the table exists
        db.create_all()

        print(f"Importing students from {'standard input' if csv_path == '-' else csv_path}...")

        failure = None
        try:
            counts = _import_rows(csv_path, verbose)
            db.session.commit()
        except SQLAlchemyError as error:
            failure = database_error_classes(error)
        if failure is not None:
            # The driver's message and the statement parameters can hold the
            # students' pre-auth keys, whether the error came from the final
            # write or from a lookup's autoflush, and a failed rollback repeats
            # them: report error classes only. Raised outside the handler, so
            # not even the context holds the original.
            failure += discard_failed_session()
            raise RuntimeError(
                f"Importing students failed with {failure}; nothing from this file "
                "was imported. Details are not shown because they can hold "
                "pre-auth keys.")

        imported_count, updated_count, skipped_count, disabled_count = counts
        print(f"\nImport complete!")
        print(f"  New imports: {imported_count}")
        print(f"  Updated: {updated_count}")
        print(f"  Skipped: {skipped_count}")
        print(f"  Total in whitelist: {StudentWhitelist.query.count()}")
        if disabled_count:
            print(f"  Warning: {disabled_count} disabled account(s) remain disabled. "
                  "See 'Account has been disabled' in docs/AUTHENTICATION.md.")


def _import_rows(csv_path, verbose):
    """Stage every row; return counts of added, updated, skipped and disabled logins."""
    imported_count = 0
    updated_count = 0
    skipped_count = 0
    disabled_logins = set()
    new_students = []
    logins = set()

    with _open_roster(csv_path) as csvfile:
        reader = csv.DictReader(csvfile)
        headers = reader.fieldnames or []

        # Detect CSV format
        is_full_canvas = 'Student' in headers and 'Section' in headers
        is_simple = 'SIS User ID' in headers and 'SIS Login ID' in headers
        has_headscale = 'headscale_key' in headers

        if not is_simple:
            print("Error: CSV must contain 'SIS User ID' and 'SIS Login ID' columns")
            sys.exit(1)

        format_name = 'Full Canvas CSV' if is_full_canvas else 'Simplified students.csv'
        if has_headscale:
            format_name += ' (with headscale keys)'
        print(f"  Format detected: {format_name}")

        for row in reader:
            login_id = row.get('SIS Login ID', '').strip().lower()
            sis_user_id = row.get('SIS User ID', '').strip()

            # Full Canvas CSV has additional fields
            full_name = row.get('Student', '').strip() if is_full_canvas else None
            student_id = row.get('ID', '').strip() if is_full_canvas else None
            section = row.get('Section', '').strip() if is_full_canvas else None

            # Skip if no login ID or if it's a metadata row
            if not login_id:
                continue
            if full_name and 'Points Possible' in full_name:
                continue

            # Canvas adds a synthetic "Test Student" to every gradebook
            # export. It carries no SIS User ID and its SIS Login ID is a
            # 40-character hex digest, so neither guard above catches it
            # and it imports as a real student: a whitelist row, a user
            # account and a pair of VLAN tags nobody owns.
            if full_name and full_name.strip().lower() in ('student, test', 'test student'):
                print(f"  Skipping Canvas Test Student")
                continue
            if not sis_user_id and len(login_id) == 40 and all(c in '0123456789abcdef' for c in login_id):
                print(f"  Skipping a row with no SIS User ID and a digest login id")
                continue

            logins.add(login_id)
            if (login_id not in disabled_logins and
                    db.session.query(User.id).filter_by(login_id=login_id, disabled=True).first()):
                disabled_logins.add(login_id)
                if verbose:
                    print(f"  Warning: {login_id} has a disabled account")

            # Check if student already exists
            existing = StudentWhitelist.query.filter_by(login_id=login_id).first()

            if existing:
                updated = False
                # Update sis_user_id if it's missing
                if sis_user_id and not existing.sis_user_id:
                    existing.sis_user_id = sis_user_id
                    updated = True
                # Update headscale_key if it's missing
                headscale_key = row.get('headscale_key', '').strip() if has_headscale else None
                if headscale_key and not existing.headscale_key:
                    existing.headscale_key = headscale_key
                    updated = True
                if updated:
                    if verbose:
                        print(f"  Updated {login_id}")
                    updated_count += 1
                else:
                    if verbose:
                        print(f"  Skipping {login_id} - already exists")
                    skipped_count += 1
                continue

            # Get headscale key if available
            headscale_key = row.get('headscale_key', '').strip() if has_headscale else None

            # Its VLAN pair follows below, once every new login is known.
            student = StudentWhitelist(
                login_id=login_id,
                sis_user_id=sis_user_id,
                full_name=full_name,
                student_id=student_id,
                section=section,
                headscale_key=headscale_key or None
            )

            db.session.add(student)
            new_students.append(student)
            imported_count += 1

    incomplete = accounts_without_pair(logins)
    if incomplete:
        db.session.rollback()
        sys.exit(
            f"Error: {len(incomplete)} login(s) in this file have an account without a VLAN pair"
            + (f" ({', '.join(incomplete)})" if verbose else " (--verbose names them)")
            + "; nothing from this file was imported. Run scripts/migrate_add_vlan.py, which gives "
            "every account without a pair a free one, or take the logins out of the file."
        )
    try:
        pairs = choose_student_pairs([student.login_id for student in new_students], User)
    except VlanPoolExhausted:
        db.session.rollback()
        sys.exit(
            f"Error: the per-student VLAN pool has no room for {len(new_students)} new students; "
            "nothing from this file was imported"
        )
    for student, (entry_vlan, internal_vlan) in zip(new_students, pairs):
        student.entry_vlan_tag, student.internal_vlan_tag = entry_vlan, internal_vlan
        if verbose:
            print(f"  Added {student.login_id} (SIS User ID: {student.sis_user_id}, "
                  f"entry VLAN: {entry_vlan}, internal VLAN: {internal_vlan})")

    return imported_count, updated_count, skipped_count, len(disabled_logins)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(
        description='Import a Canvas export, students.csv or students_merged.csv '
                    'into the student whitelist.',
        epilog='Examples: import_students.py ./Grades-export.csv | '
               'import_students.py ./data/students_merged.csv | '
               'import_students.py - < students.csv')
    parser.add_argument('csv_path', help="the CSV file, or '-' to read it from standard input")
    parser.add_argument('--verbose', action='store_true',
                        help="print each student's login and SIS user ID")
    args = parser.parse_args()
    import_students_from_csv(args.csv_path, verbose=args.verbose)
