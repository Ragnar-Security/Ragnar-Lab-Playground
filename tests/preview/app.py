"""The portal with pretend data, to look at its pages on your own computer.

    uv run python -m tests.preview.app

Then open http://127.0.0.1:5098/components for all parts of the interface, or
sign in at http://127.0.0.1:5098/ as "staff" or "student"; the password is the
same word. Like the test suite, it needs Linux or WSL. It talks to no lab
server, keeps its data in a temporary file and only listens on this computer.

check_pages.py uses the same app to check the pages in a browser.
"""

import importlib
import os
import pkgutil
import tempfile
from datetime import datetime, timedelta
from pathlib import Path

# Never the lab catalog of an operator. Has to be set before app is imported.
os.environ['TEMPLATES_FILE'] = str(
    Path(__file__).resolve().parents[1] / 'fixtures' / 'templates.yaml')

from flask import Blueprint, render_template, request

from app import create_app
from app.config import KOTH_TEAM_COLORS
from app.models import User, VMRecord, db
from app.page_context import render_page
from tests.preview import scenarios

HOST, PORT = '127.0.0.1', 5098

# Names as bad as they get: long, without a space, and with markup in them.
LONG_NAME = 'Extraordinarily-Long-Name-Without-Any-Space-In-It-0123456789'
HOSTILE_NAME = '<img src=x onerror="document.title=\'broken\'"> & "Co" </script>'
LONG_LOGIN = 'first.middle.last-name-that-goes-on@students.example.edu'

preview = Blueprint('preview', __name__, template_folder='templates',
                    static_folder='static', static_url_path='/preview')


@preview.route('/components')
def components():
    """Every component in every state. Shown without signing in, as the account
    in ?login=."""
    user = User.query.filter_by(login_id=request.args.get('login', 'staff')).first_or_404()
    return render_page('components.html', user, 'launch', long_name=LONG_NAME,
                       hostile_name=HOSTILE_NAME, team_colors=KOTH_TEAM_COLORS)


@preview.route('/preview/<any(signin, register, "reset-password"):page>')
def account_page(page):
    """A page for people who are not signed in."""
    return render_template(f'pages/{page.replace("-", "_")}.html')


def _add_account(login, is_admin, lab_minutes):
    """An account whose password is its login, with one lab per entry of
    `lab_minutes`, which says how long the lab still runs."""
    user = User(login_id=login, full_name=login, is_admin=is_admin, session_version=1)
    user.set_password(login)
    db.session.add(user)
    db.session.flush()
    for number, minutes in enumerate(lab_minutes, 1):
        db.session.add(VMRecord(
            vmid=user.id * 100 + number, vm_name=f'student-{login}-{number}', vm_type='qemu',
            node='node1', template_name=f'lab {number}/attacker', student_name=login,
            created_by_user_id=user.id, expires_at=datetime.now() + timedelta(minutes=minutes)))


def _load_scenarios(app):
    for name in sorted(module.name for module in pkgutil.iter_modules(scenarios.__path__)):
        importlib.import_module(f'{scenarios.__name__}.{name}').register(app)


def create_preview_app():
    folder = tempfile.mkdtemp(prefix='portal-preview-')
    app = create_app(testing=True, test_config={
        'SQLALCHEMY_DATABASE_URI': f'sqlite:///{folder}/preview.db',
        'SITE_NAME': 'Lab Playground',
        'SITE_ORG': 'Example University',
    })
    # The preview is served without HTTPS.
    app.config['SESSION_COOKIE_SECURE'] = False
    app.register_blueprint(preview)
    with app.app_context():
        db.create_all()
        _add_account('staff', True, [43, 200])
        _add_account('student', False, [])
        _add_account(LONG_LOGIN, True, [43])
        db.session.commit()
        _load_scenarios(app)
    return app


if __name__ == '__main__':
    create_preview_app().run(HOST, PORT)
