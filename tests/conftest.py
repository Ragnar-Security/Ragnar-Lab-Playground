"""
Test configuration and fixtures
Provides shared test utilities and fixtures
"""

import os
import pytest
import tempfile
import yaml
# Tests must never inherit an operator's untracked deployment catalog.
os.environ['TEMPLATES_FILE'] = os.path.join(
    os.path.dirname(__file__), 'fixtures', 'templates.yaml'
)

from app import create_app
from app.backends import reset_backends_for_tests
from app.models import db


def pytest_collection_modifyitems(items):
    """Record each test's id on its JUnit test case. JUnit names a test by a
    dotted class path that cannot always be mapped back to a file, and CI's
    skip allowlist (.github/scripts/account_tests.py) matches exact ids."""
    for item in items:
        item.user_properties.append(('nodeid', item.nodeid))


@pytest.fixture
def app():
    """Create application for testing, backed by its own SQLite file.

    A file, not create_app(testing=True)'s in-memory default: that engine is
    one connection shared by every thread, so a background thread returning
    it to the pool rolls back the request thread's uncommitted writes.
    """
    db_fd, db_path = tempfile.mkstemp()

    # The URI must be set before init_app, which builds the engine.
    app = create_app(testing=True, test_config={
        'SQLALCHEMY_DATABASE_URI': f'sqlite:///{db_path}',
        'WTF_CSRF_ENABLED': False,
    })

    # Create tables
    with app.app_context():
        db.create_all()

    yield app

    # Cleanup
    with app.app_context():
        db.session.remove()
        db.drop_all()
        db.engine.dispose()
    os.close(db_fd)
    os.unlink(db_path)


@pytest.fixture(autouse=True)
def _isolated_untracked_survivors_file(tmp_path, monkeypatch):
    """Keep the failed-deploy fallback file out of the checkout's data/."""
    monkeypatch.setenv(
        'UNTRACKED_SURVIVORS_FILE', str(tmp_path / 'untracked-survivors.jsonl'))


@pytest.fixture(autouse=True)
def _isolated_backend_registry():
    """Backends are process singletons: without this, one test's stateful
    fake or patched Proxmox client answers the next test's calls."""
    reset_backends_for_tests()
    yield
    reset_backends_for_tests()


@pytest.fixture
def client(app):
    """Create test client"""
    return app.test_client()


def create_test_templates_yaml():
    """Create a test templates.yaml configuration"""
    return {
        'deployment_groups': [
            {
                'display_name': 'test-homework',
                'description': 'Test Homework Assignment',
                'enabled': True,
                'uptime_minutes': 120,
                'extend_time_minutes': 60,
                'templates': [
                    {
                        'name': 'webserver',
                        'type': 'lxc',
                        'memory': 2048,
                        'cores': 2,
                        'storage': 20,
                        'storage_device': 'local-lvm',
                        'ostemplate': 'local:vztmpl/debian-11-standard_11.3-1_amd64.tar.zst'
                    },
                    {
                        'name': 'database',
                        'type': 'lxc',
                        'memory': 4096,
                        'cores': 4,
                        'storage': 40,
                        'storage_device': 'local-lvm',
                        'ostemplate': 'local:vztmpl/debian-11-standard_11.3-1_amd64.tar.zst'
                    }
                ]
            }
        ]
    }


def write_test_templates_file(path):
    """Write test templates configuration to file"""
    config = create_test_templates_yaml()
    with open(os.path.join(path, 'templates.yaml'), 'w') as f:
        yaml.dump(config, f)


@pytest.fixture
def mock_proxmox_task_success():
    """Mock successful Proxmox task completion"""
    return {'success': True, 'status': 'stopped'}


@pytest.fixture
def mock_proxmox_task_failure():
    """Mock failed Proxmox task"""
    return {'success': False, 'status': 'stopped', 'error': 'Clone failed'}
