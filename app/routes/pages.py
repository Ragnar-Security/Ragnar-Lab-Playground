"""
Page rendering routes: the pages people open in a browser.

They only send the frame of a page. Its content comes from the JSON routes,
which check access themselves; the checks here decide who sees which page.
"""

from functools import wraps

from flask import Blueprint, make_response, redirect, render_template, request, url_for

from ..auth import get_authenticated_user
from ..page_context import has_vpn_page, render_page, safe_next

# Create pages blueprint
pages_bp = Blueprint('pages', __name__)


def page_login_required(view):
    """For a page: whoever is not signed in goes to the sign-in form and comes
    back afterwards. JSON routes use auth.login_required, which answers 401.
    The view gets the signed-in user as its first argument."""
    @wraps(view)
    def checked(*args, **kwargs):
        user = get_authenticated_user()
        if user is None:
            return redirect(url_for('api.pages.index', next=request.path))
        return view(user, *args, **kwargs)
    return checked


def page_admin_required(view):
    """Like page_login_required, and answers 403 to anyone who is not staff."""
    @wraps(view)
    @page_login_required
    def checked(user, *args, **kwargs):
        if not user.is_admin:
            return render_template(
                'pages/error.html', title='No access',
                message='Your account cannot open this page.'), 403
        return view(user, *args, **kwargs)
    return checked


@pages_bp.route('/')
def index():
    """The sign-in form. Whoever is signed in goes on to the page in ?next=, or
    to the labs to launch.

    So the form only has to open its own address again after signing in, and no
    script ever decides where to go.
    """
    if get_authenticated_user() is None:
        return render_template('pages/signin.html')
    return redirect(safe_next(request.args.get('next')) or url_for('api.pages.launch_page'))


@pages_bp.route('/launch')
@page_login_required
def launch_page(user):
    return render_page('pages/launch.html', user, 'launch')


@pages_bp.route('/labs')
@page_login_required
def labs_page(user):
    return render_page('pages/labs.html', user, 'labs')


@pages_bp.route('/vpn')
@page_login_required
def vpn_page(user):
    """Sites without a VPN have no such page; an old bookmark still works.

    The page learns whether the account has a key, never the key itself."""
    if not has_vpn_page():
        return redirect(url_for('api.pages.launch_page'))
    return render_page('pages/vpn.html', user, 'vpn', has_vpn_key=bool(user.headscale_key))


@pages_bp.route('/all-labs')
@page_admin_required
def all_labs_page(user):
    return render_page('pages/all_labs.html', user, 'all_labs')


@pages_bp.route('/people')
@page_admin_required
def people_page(user):
    return render_page('pages/people.html', user, 'people')


@pages_bp.route('/groups')
@page_admin_required
def groups_page(user):
    return render_page('pages/groups.html', user, 'groups')


@pages_bp.route('/lab-access')
@page_admin_required
def lab_access_page(user):
    return render_page('pages/lab_access.html', user, 'lab_access')


@pages_bp.route('/settings')
@page_admin_required
def settings_page(user):
    return render_page('pages/settings.html', user, 'settings')


@pages_bp.route('/register')
def register_page():
    if get_authenticated_user() is not None:
        return redirect(url_for('api.pages.launch_page'))
    return render_template('pages/register.html')


@pages_bp.route('/reset-password')
def reset_password_page():
    """Password reset page, including the landing page of admin-issued links.

    The link's token sits in the URL fragment, which browsers never send, so
    this route cannot see it; the page script reads it. Somebody who is signed
    in gets the same page: a browser keeps the fragment when it is redirected,
    so the token would stay in the address of the next page. no-referrer is
    defense in depth: a fragment is never part of a Referer, but a later change
    to the link format must not leak it.
    """
    user = get_authenticated_user()
    response = make_response(render_template(
        'pages/reset_password.html', signed_in_as=user.login_id if user else None))
    response.headers['Referrer-Policy'] = 'no-referrer'
    return response
