"""
Lab Playground application package

This package contains all application modules for managing Proxmox VMs.

Modules:
    - config: Configuration management
    - models: Database models
    - proxmox_service: Proxmox API integration
    - template_manager: VM template management
    - tasks: Background tasks
    - routes: Flask API endpoints
"""

import secrets

from flask import Flask
from flask_sqlalchemy import SQLAlchemy
import urllib3
from werkzeug.middleware.proxy_fix import ProxyFix

from .config import (
    PROXMOX_VERIFY_SSL,
    config,
    is_production,
    session_cookie_settings,
    trusted_proxy_hops,
    validate_config,
)
from .models import db

# With verification off, urllib3 would warn on every Proxmox request;
# validate_config() says it once at startup instead. With verification on,
# the warning stays live so any other unverified request is still visible.
if not PROXMOX_VERIFY_SSL:
    urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

__version__ = "2.2.1"
__all__ = ["create_app", "db"]


def create_app(testing=False, test_config=None, start_background_tasks=True,
               check_vlan_layout=True):
    """
    Application factory function

    Creates and configures the Flask application with all blueprints and settings.

    Args:
        testing: If True, use SQLite in-memory and skip config validation
        test_config: Optional mapping applied over the testing defaults
            before the database is initialized, e.g. a per-test
            SQLALCHEMY_DATABASE_URI. Flask-SQLAlchemy builds the engine in
            init_app, so setting the URI afterwards has no effect.
        start_background_tasks: If False, do not resume the KOTH scorer.
            One-shot tools (the network-slot export) run beside a live
            server and must not start a second one.
        check_vlan_layout: If False, skip the startup VLAN layout checks;
            only scripts/accept_vlan_layout.py, which exists to resolve
            what they refuse, passes it.

    Returns:
        Flask: Configured Flask application
    """
    if test_config is not None and not testing:
        raise ValueError('test_config requires testing=True')

    app = Flask(__name__, template_folder='../templates', static_folder='../static')

    # Load configuration
    app.config.from_object(config)

    if testing:
        app.config['TESTING'] = True
        app.config['SQLALCHEMY_DATABASE_URI'] = 'sqlite:///:memory:'
        app.config['SECRET_KEY'] = 'test-secret-key'
        # Clear MySQL-only pool options inherited from ProductionConfig.
        # SQLite uses StaticPool which rejects pool_size/max_overflow/etc.
        app.config['SQLALCHEMY_ENGINE_OPTIONS'] = {}
        if test_config is not None:
            app.config.update(test_config)
    else:
        # Validate configuration in non-test mode
        if not config.TESTING:
            try:
                validate_config()
            except ValueError as e:
                import logging
                logging.getLogger(__name__).error(f"Configuration error: {e}")
                raise
        # A missing bind mount must fail the container immediately instead of
        # presenting an apparently healthy portal with no deployment groups.
        from .template_manager import load_template_config
        load_template_config()

    # Sessions are signed cookies; server-side revocation uses User.session_version.
    # `or`, not a getenv default: Compose passes an unset variable as an empty
    # string, and an empty key would leave the app unable to sign sessions.
    # In production validate_config() has already refused a missing key.
    import os
    if not testing:
        app.config['SECRET_KEY'] = os.getenv('SECRET_KEY') or secrets.token_hex(32)
    app.config.update(session_cookie_settings())

    proxy_hops = trusted_proxy_hops()
    if proxy_hops:
        # request.remote_addr then names the real client, which the attempt
        # limits on sign-in, registration and password reset key on.
        app.wsgi_app = ProxyFix(app.wsgi_app, x_for=proxy_hops)
    elif is_production() and not testing:
        app.logger.warning(
            "TRUSTED_PROXY_HOPS=0: behind a reverse proxy every client then "
            "shares the proxy's address, and one person's failed sign-ins can "
            "block everyone. Set it to the number of proxies in front of the "
            "portal, or ignore this if clients connect to it directly.")

    # Initialize database
    db.init_app(app)

    # A student pair outside VLAN_BANDS, or a VLAN_BANDS changed under stored
    # pairs, leaves students without their networks, so startup refuses.
    if check_vlan_layout and not testing and not app.config.get('TESTING'):
        from .vlan_allocator import check_stored_vlan_tags
        with app.app_context():
            check_stored_vlan_tags()

    from . import csrf
    csrf.init_app(app)

    from . import lab_jobs
    lab_jobs.init_app(app, testing=testing)

    # Register blueprints
    from .routes import api
    from .auth import auth
    app.register_blueprint(api)
    app.register_blueprint(auth, url_prefix='/auth')

    # Before the supervisor goes on with the destroys of the last process
    from .lab_destroy import work_of
    app.extensions['lab_jobs'].destroy_work = work_of

    from .page_context import keep_pages_private, restrict_pages
    app.after_request(keep_pages_private)
    app.after_request(restrict_pages)

    @app.context_processor
    def inject_site_configuration():
        return {
            'site_name': app.config['SITE_NAME'],
            'site_brand_tag': app.config['SITE_BRAND_TAG'],
            'site_org': app.config['SITE_ORG'],
            'vpn_login_server': app.config['VPN_LOGIN_SERVER'],
            'vpn_mode': app.config['VPN_MODE'],
            'vpn_name': app.config['VPN_NAME'],
            'vpn_instructions_url': app.config['VPN_INSTRUCTIONS_URL'],
            'vpn_instructions': app.config['VPN_INSTRUCTIONS'],
            'self_service_password_reset': app.config['SELF_SERVICE_PASSWORD_RESET'],
        }

    
    # Database tables are managed externally (e.g., with migrations)

    # KOTH scheduler resume.
    if start_background_tasks and not app.config.get('TESTING'):
        with app.app_context():
            try:
                from .models import KothGame
                # A game still 'deploying' lost its deploy with the last
                # process. It stays that way: its machines have to be cleaned
                # up first, which is what Force reset on its page does.
                for g in KothGame.query.filter_by(status='deploying'):
                    app.logger.warning(
                        "KOTH game %d (%r) was being deployed when the portal "
                        "stopped; reset it on /admin/koth", g.id, g.name)
                # Resume the scoring loop if a game is currently active.
                if KothGame.query.filter_by(is_active=True).first():
                    from . import koth_scorer
                    koth_scorer.start_scheduler(app)
            except Exception as e:
                app.logger.warning(
                    "Could not resume the KOTH scorer: %s", e)

    return app
