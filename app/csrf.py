"""Refuse state-changing requests that another website made a browser send.

The session cookie's SameSite attribute does not cover this: sign-in needs no
cookie, an operator may set SESSION_COOKIE_SAMESITE=None, and a sibling
subdomain counts as the same site.

Browsers say where a request comes from, and page scripts cannot change what
they say. Sec-Fetch-Site is sent on HTTPS and localhost; Origin covers plain
HTTP and older browsers. A client that sends neither is not a browser, so it
carries nobody's cookies but its own.
"""

import logging
from urllib.parse import urlsplit

from flask import jsonify, request

logger = logging.getLogger(__name__)

SAFE_METHODS = frozenset({'GET', 'HEAD', 'OPTIONS', 'TRACE'})


def _without_default_port(host):
    return host.lower().removesuffix(':80').removesuffix(':443')


def _is_own_origin(origin):
    """Whether `origin` names the host this request was sent to.

    The scheme is not compared, because the app does not always know it: it is
    told by the nearest proxy only. With two of them, or with TRUSTED_PROXY_HOPS
    left at 0, an https page would look like one from elsewhere. It matters
    little: for an https portal, browsers send Sec-Fetch-Site, which does
    distinguish the schemes and is looked at first."""
    try:
        origin_host = urlsplit(origin).netloc
    except ValueError:
        return False
    return bool(origin_host) and (
        _without_default_port(origin_host) == _without_default_port(request.host))


def is_from_browser():
    """Whether a browser sent this changing request: it names at least one of the
    two, and other clients normally name neither."""
    return 'Sec-Fetch-Site' in request.headers or 'Origin' in request.headers


def _is_cross_site():
    fetch_site = request.headers.get('Sec-Fetch-Site')
    if fetch_site is not None:
        # 'none' is the user's own action, such as a bookmark.
        return fetch_site not in ('same-origin', 'none')
    origin = request.headers.get('Origin')
    return origin is not None and not _is_own_origin(origin)


def refuse_cross_site_requests():
    if request.method in SAFE_METHODS or not _is_cross_site():
        return None
    logger.warning(
        "Refused a cross-site %s to %s (Sec-Fetch-Site %r, Origin %r, Host %r)",
        request.method, request.endpoint, request.headers.get('Sec-Fetch-Site'),
        request.headers.get('Origin'), request.host)
    return jsonify({
        'success': False,
        'error': 'This request came from another website and was refused. '
                 'Open the portal itself and try again.',
    }), 403


def init_app(app):
    app.before_request(refuse_cross_site_requests)
