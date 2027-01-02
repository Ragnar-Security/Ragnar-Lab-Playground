"""The new account pages at the real addresses, for the preview and the browser
tests. The portal itself still answers /, /register and /reset-password with
the old pages."""

from flask import make_response, redirect, render_template, request

from app.auth import get_authenticated_user
from app.page_context import safe_next


def serve_new_account_pages(app):
    """Replaces the three routes by ones with the same rules and the new pages."""
    def index():
        if get_authenticated_user() is None:
            return render_template('pages/signin.html')
        return redirect(safe_next(request.args.get('next')) or '/launch')

    def register_page():
        return render_template('pages/register.html')

    def reset_password_page():
        response = make_response(render_template('pages/reset_password.html'))
        response.headers['Referrer-Policy'] = 'no-referrer'
        return response

    app.view_functions.update({'api.pages.index': index,
                               'api.pages.register_page': register_page,
                               'api.pages.reset_password_page': reset_password_page})
