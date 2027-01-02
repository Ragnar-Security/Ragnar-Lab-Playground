"""What every page for signed-in people needs: its navigation and status bar.

Render such a page with render_page(). The list of pages is PAGES; adding a
page means adding it there and giving it a route.
"""

from dataclasses import dataclass
from datetime import datetime

from flask import current_app, render_template, session
from sqlalchemy import and_, or_

from .models import StudentGroupMember, VMRecord, db


@dataclass(frozen=True)
class Page:
    """One entry of the navigation. `key` is the number in front of it, which
    is also its keyboard shortcut and stays the same when another page is not
    available."""
    name: str
    path: str
    label: str
    key: int
    staff: bool = False


PAGES = (
    Page('launch', '/launch', 'launch', 1),
    Page('labs', '/labs', 'my labs', 2),
    Page('vpn', '/vpn', 'vpn', 3),
    Page('koth', '/koth', 'koth', 4),
    Page('all_labs', '/all-labs', 'all labs', 5, staff=True),
    Page('people', '/people', 'people', 6, staff=True),
    Page('groups', '/groups', 'groups', 7, staff=True),
    Page('lab_access', '/lab-access', 'lab access', 8, staff=True),
    Page('settings', '/settings', 'settings', 9, staff=True),
)

# Where a person may be sent after signing in: pages that only show something.
# The page to run a game is not in the navigation.
_PAGE_PATHS = frozenset(page.path for page in PAGES) | {'/admin/koth'}


def has_vpn_page():
    return current_app.config['VPN_MODE'] != 'none'


def safe_next(path):
    """`path` if it is a page of this portal, otherwise None.

    It comes from the address bar, so a link somebody sent can contain
    anything. Only a list of known pages is safe: a check for "starts with a
    slash" lets //evil.example through, and would allow /auth/logout."""
    return path if path in _PAGE_PATHS else None


def _navigation(user, current):
    """The pages this person has. Staff pages are left out for everyone else,
    not hidden: a student's page must not say that they exist."""
    return [
        {'path': page.path, 'label': page.label, 'key': page.key,
         'staff': page.staff, 'current': page.name == current}
        for page in PAGES
        if (user.is_admin or not page.staff)
        and (page.name != 'vpn' or has_vpn_page())
    ]


def _lab_summary(user):
    """How many labs of this person run, and the seconds until the first ends.

    Counts what "my labs" shows: labs they started and labs of the groups they
    are in now. The machines of one launch are one lab; a machine from before
    launches were recorded is a lab of its own. Left out are the
    machines of a game, which end with the game, and everything that is being
    removed: labs whose time is up, labs their owner has replaced, and what a
    failed launch has left behind.
    Seconds and not a time, because the clock of the browser may be wrong.
    """
    from .routes.vm_creation import FAILED_DEPLOY_MARKER
    now = datetime.now()
    groups = db.select(StudentGroupMember.group_id).where(
        StudentGroupMember.user_id == user.id)
    started = VMRecord.created_by_user_id == user.id
    if not user.is_admin:
        # After leaving a group, its labs are no longer theirs, even if they
        # started them (see visible_vm_query).
        started = and_(started, VMRecord.owner_group_id.is_(None))
    rows = db.session.execute(
        db.select(VMRecord.id, VMRecord.deployment_id, VMRecord.expires_at)
        .where(VMRecord.destroyed.is_(False),
               VMRecord.koth_game_id.is_(None),
               VMRecord.expires_at > now,
               VMRecord.replaced_at.is_(None),
               ~VMRecord.template_name.startswith(f'{FAILED_DEPLOY_MARKER}/'),
               or_(started, VMRecord.owner_group_id.in_(groups)))).all()
    labs = {launch or f'record-{number}' for number, launch, _ in rows}
    if not labs:
        return {'labs': 0, 'seconds_left': None}
    next_end = min(expires_at for _, _, expires_at in rows)
    return {'labs': len(labs), 'seconds_left': int((next_end - now).total_seconds())}


def keep_answers_private(response):
    """After every request: what a signed-in person gets is not stored.

    Such a page names the person and shows what their role allows. A stored
    copy would still show the staff pages to somebody who is not staff any
    more, and the last person's page to whoever presses Back after they have
    signed out. The data of the pages says even more: the flags and the team
    tokens of a game are in it. Every page and every JSON answer is covered, so
    no route can forget it."""
    if response.mimetype in ('text/html', 'application/json') and 'user_id' in session:
        response.headers['Cache-Control'] = 'private, no-store'
    return response


# What a page of the portal may load and do: only what the portal itself serves,
# and no script or style that is written into the HTML. So markup that gets into
# a page by mistake runs nothing and sends nothing anywhere.
CONTENT_SECURITY_POLICY = '; '.join((
    "default-src 'self'", "script-src 'self'", "style-src 'self'", "font-src 'self'",
    "img-src 'self' data:", "connect-src 'self'", "object-src 'none'", "base-uri 'none'",
    "form-action 'self'", "frame-ancestors 'self'"))


def restrict_pages(response):
    """After every request: send the policy with every HTML answer, error pages
    of the framework included."""
    if response.mimetype == 'text/html':
        response.headers['Content-Security-Policy'] = CONTENT_SECURITY_POLICY
    return response


def render_page(template, user, current, **values):
    """Render a template that extends layout/page.html for `user`. `current` is
    the name of the page in PAGES, which marks its tab."""
    return render_template(
        template,
        nav=_navigation(user, current),
        viewer={'login': user.login_id, 'is_staff': bool(user.is_admin)},
        summary=_lab_summary(user),
        **values)
