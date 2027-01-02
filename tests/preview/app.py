"""The portal with pretend data, to look at its pages on your own computer.

    docker compose -f docker-compose.preview.yml up --build

or, in Linux or WSL, without Docker:

    uv run python -m tests.preview.app

Then open http://localhost:5098/ and sign in; the password is the same word:

    staff      runs everything, and only watches the game
    student    has labs in many states, and plays in Team One
    player     plays in Team One too, for a second browser
    newcomer   has no lab and no team, and can launch a lab

A game of King of the Hill runs for two hours from each start: two rival teams
take hosts and submit flags, and on /preview/game you do the same
(scenarios/live_game.py). /components shows all parts of the interface.

It is the portal itself, and it reaches nothing outside this computer
(outside.py): catalog.yaml describes the labs, and the files in scenarios/ bring
the data. Launches and destroys run as they do in the portal, with pretend
servers that need some seconds for each step (proxmox.py, scenarios/seed.py).
"Faulty Server" always fails to start. Nobody knows at first what became of
"Silent Server"; the portal has found out after some minutes.

States that are hard to reach are examples: /preview/cases lists them, and ?case=
in the address of a page shows one (examples.py).
The data is in a temporary folder, new at every start and removed at the end.

check_pages.py uses the same app to check the pages in a browser. It wants names
as bad as they get, which --bad-names also brings here.
"""

import importlib
import os
import pkgutil
import sys
import tempfile
import threading
from pathlib import Path

from tests.preview import outside

# Removed when this process ends normally.
_folder = tempfile.TemporaryDirectory(prefix='portal-preview-', ignore_cleanup_errors=True)
DATA = Path(_folder.name)
# Before app is imported, which reads its settings then.
outside.cut_off()
os.environ.update({
    'TEMPLATES_FILE': str(Path(__file__).resolve().parent / 'catalog.yaml'),
    'UNTRACKED_SURVIVORS_FILE': str(DATA / 'untracked-survivors.jsonl'),
    'ENABLED_BACKENDS': 'proxmox,aws,gcp',
    'AWS_REGION': 'us-east-1', 'AWS_MAX_VMS': '30',
    'GCP_REGION': 'us-east1', 'GCP_MAX_VMS': '30', 'GCP_ROUTER_INSTANCE': 'router',
})

from flask import Blueprint, request
from werkzeug.serving import make_server

from app import create_app, launch_claims
from app.config import KOTH_TEAM_COLORS
from app.lab_jobs import start_supervisor
from app.models import BackendHealth, User, db
from app.page_context import render_page
from app.tasks import check_and_destroy_expired_vms
from tests.preview import examples, scenarios

# Only this computer. The container has an address of its own, which
# docker-compose.preview.yml publishes to this computer only.
HOST, PORT = os.environ.get('PREVIEW_HOST', '127.0.0.1'), outside.PORT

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


def _add_account(login, full_name, is_admin, vpn_key=None):
    """An account whose password is its login."""
    user = User(login_id=login, full_name=full_name, is_admin=is_admin, session_version=1,
                headscale_key=vpn_key)
    user.set_password(login)
    db.session.add(user)


def _load_scenarios(app):
    for name in sorted(module.name for module in pkgutil.iter_modules(scenarios.__path__)):
        importlib.import_module(f'{scenarios.__name__}.{name}').register(app)


def _in_a_thread(work):
    threading.Thread(target=work, daemon=True).start()


def create_preview_app(pace=1, bad_names=False):
    """`pace` 0: the pretend servers need no time. `bad_names` gives some people
    and groups names that are very long or hold markup."""
    app = create_app(testing=True, test_config={
        'SQLALCHEMY_DATABASE_URI': f'sqlite:///{tempfile.mkdtemp(dir=DATA)}/preview.db',
        'SITE_NAME': 'Lab Playground',
        'SITE_ORG': 'Example University',
        'SUPPORT_CONTACT': 'help@example.edu',
        'VPN_LOGIN_SERVER': 'https://vpn.example.edu',
    })
    # The preview is served without HTTPS.
    app.config['SESSION_COOKIE_SECURE'] = False
    app.extensions['preview_bad_names'] = bad_names
    app.extensions['preview_proxmox'] = outside.replace_services(app, DATA / 'alerts.log')
    examples.register(app, preview)
    app.register_blueprint(preview)
    with app.app_context():
        db.create_all()
        _add_account('staff', 'Kim Keeper', True)
        # "staff" has no key, which the VPN page also has to show.
        _add_account('student', 'Sam Sample', False, vpn_key='example-key-0123456789abcdef')
        _add_account('newcomer', 'Nele New', False, vpn_key='example-key-abcdef0123456789')
        _add_account(LONG_LOGIN, LONG_NAME if bad_names else 'Alex Example', True,
                     vpn_key='example-key-fedcba9876543210')
        _add_account('player', 'Pat Player', False, vpn_key='example-key-9876543210fedcba')
        db.session.commit()
        _load_scenarios(app)
        # The examples need a place that is down. Here every lab can be launched.
        BackendHealth.query.delete()
        db.session.commit()
    for server in (app.extensions['preview_proxmox'], *app.extensions['preview_clouds']):
        server.pace = pace
    # As in the portal: jobs run in threads, and their steps are stored meanwhile.
    app.extensions['lab_job_spawn'] = _in_a_thread
    start_supervisor(app)
    return app


def remove_what_has_ended(app):
    """What the portal does once a minute: labs whose time is up, and launches
    that nobody has confirmed."""
    # Nobody looks at a preview for half an hour.
    launch_claims.SETTLE_SECONDS = 60
    _in_a_thread(lambda: check_and_destroy_expired_vms(app))


if __name__ == '__main__':
    # Not app.run(): it looks for the address of this computer by connecting to
    # another one.
    portal = create_preview_app(bad_names='--bad-names' in sys.argv)
    remove_what_has_ended(portal)
    scenarios.live_game.start(portal, _in_a_thread)
    server = make_server(HOST, PORT, portal, threaded=True)
    print(f'The preview is ready: http://localhost:{PORT}', flush=True)
    server.serve_forever()
