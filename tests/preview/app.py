"""The portal with pretend data, to look at its pages on your own computer.

    docker compose -f docker-compose.preview.yml up --build

or, in Linux or WSL, without Docker:

    uv run python -m tests.preview.app

Then open http://localhost:5098/ and sign in as "staff" or "student"; the
password is the same word. /preview/cases lists every state a page can show,
and /components all parts of the interface.

It talks to no lab server: catalog.yaml describes the labs, examples.py answers
what the portal cannot answer yet, and the files in scenarios/ bring the data.
The data is in a temporary folder and new at every start.

check_pages.py uses the same app to check the pages in a browser.
"""

import importlib
import os
import pkgutil
import tempfile
from pathlib import Path

DATA = Path(tempfile.mkdtemp(prefix='portal-preview-'))
# Never the settings or files of an operator. Set before app is imported.
os.environ.update({
    'TEMPLATES_FILE': str(Path(__file__).resolve().parent / 'catalog.yaml'),
    'UNTRACKED_SURVIVORS_FILE': str(DATA / 'untracked-survivors.jsonl'),
    'ENABLED_BACKENDS': 'proxmox,aws,gcp',
    'AWS_REGION': 'us-east-1', 'AWS_MAX_VMS': '30',
    'GCP_REGION': 'us-east1', 'GCP_MAX_VMS': '30',
})

from flask import Blueprint, render_template, request

from app import create_app
from app.config import KOTH_TEAM_COLORS
from app.models import User, db
from app.page_context import render_page
from tests.preview import examples, scenarios

# Only this computer. The container has an address of its own, which
# docker-compose.preview.yml publishes to this computer only.
HOST, PORT = os.environ.get('PREVIEW_HOST', '127.0.0.1'), 5098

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


def _add_account(login, full_name, is_admin):
    """An account whose password is its login."""
    user = User(login_id=login, full_name=full_name, is_admin=is_admin, session_version=1)
    user.set_password(login)
    db.session.add(user)


def _load_scenarios(app):
    for name in sorted(module.name for module in pkgutil.iter_modules(scenarios.__path__)):
        importlib.import_module(f'{scenarios.__name__}.{name}').register(app)


def create_preview_app():
    app = create_app(testing=True, test_config={
        'SQLALCHEMY_DATABASE_URI': f'sqlite:///{tempfile.mkdtemp(dir=DATA)}/preview.db',
        'SITE_NAME': 'Lab Playground',
        'SITE_ORG': 'Example University',
    })
    # The preview is served without HTTPS.
    app.config['SESSION_COOKIE_SECURE'] = False
    examples.register(app, preview)
    app.register_blueprint(preview)
    with app.app_context():
        db.create_all()
        _add_account('staff', 'Kim Keeper', True)
        _add_account('student', 'Sam Sample', False)
        _add_account(LONG_LOGIN, LONG_NAME, True)
        db.session.commit()
        _load_scenarios(app)
    return app


if __name__ == '__main__':
    create_preview_app().run(HOST, PORT)
