#!/usr/bin/env python3
"""
Proxmox VM Automation - Production Entry Point
Production WSGI application entry point for Gunicorn

This module creates the Flask application and starts background tasks
in a production-safe manner using Gunicorn workers.
"""

# gevent monkey-patching MUST run before any stdlib import that touches
# socket / ssl / threading / select. The gunicorn gevent worker also
# patches, but doing it here too ensures the Flask app + APScheduler load
# under the patched stdlib regardless of how this module is imported.
from gevent import monkey
monkey.patch_all()

import threading
import sys
import os
import time
import logging

# Configure logging
logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s'
)
logger = logging.getLogger(__name__)

# Add project root to path
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from app import create_app
from app.lab_jobs import start_supervisor
from app.tasks import check_and_destroy_expired_vms, initialize_vm_monitoring, resume_koth

# Flag to ensure background tasks only start once per worker
_background_tasks_started = False
_background_tasks_lock = threading.Lock()


# How long to wait for a worker that is shutting down and still has the lock.
LOCK_RETRY_SECONDS = 5


def _wait_for_lock(app):
    """Wait until this is the only worker with background tasks.

    Uses a file lock, which the system gives back when a process ends. It is
    asked for again and again: an old worker that is shutting down may still
    have it, and until this one has it, nobody may launch or destroy a lab,
    because the old one may still be doing so.
    """
    import fcntl
    lock_file = open('/tmp/vm_automation_primary_worker.lock', 'w')
    while True:
        try:
            # Not blocking: a greenlet that waits in flock() stops all others.
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            break
        except OSError:
            logger.info("Another worker is running background tasks; asking again in %d s "
                        "(PID: %s)", LOCK_RETRY_SECONDS, os.getpid())
            time.sleep(LOCK_RETRY_SECONDS)
    # Keep the file open: closing it would give the lock back.
    app.config['_worker_lock_file'] = lock_file
    logger.info("Acquired primary worker lock - starting background tasks (PID: %s)", os.getpid())


def _run_background_tasks(app):
    """Run the background tasks for as long as this process does."""
    try:
        _wait_for_lock(app)
        start_supervisor(app)
    except BaseException:
        # Without the supervisor nobody could ever launch or destroy a lab here.
        # Nothing has begun yet, so the process ends, and Gunicorn starts another.
        logger.critical("The background tasks could not start; this worker ends", exc_info=True)
        os._exit(1)
    resume_koth(app)
    try:
        check_and_destroy_expired_vms(app)
    except Exception as e:
        logger.error(f"Background task error: {e}", exc_info=True)


def start_background_tasks(app):
    """Start all background tasks as daemon threads, once per process."""
    global _background_tasks_started

    with _background_tasks_lock:
        if _background_tasks_started:
            logger.info("Background tasks already started in this worker")
            return
        _background_tasks_started = True
    threading.Thread(target=_run_background_tasks, args=(app,), daemon=True,
                     name='VMExpirationChecker').start()


# Create Flask app
logger.info("Creating Flask application...")
app = create_app()
logger.info("✓ Flask app created")

# Initialize VM monitoring from database
logger.info("Initializing VM monitoring...")
initialize_vm_monitoring(app)
logger.info("✓ VM monitoring initialized")

# Start background tasks
start_background_tasks(app)

# Log production startup
logger.info("Proxmox VM Automation Server ready (Production Mode)")
logger.info("Worker PID: %s", os.getpid())


if __name__ == '__main__':
    # This block is for testing only - production should use Gunicorn
    logger.warning("Running with Flask development server - NOT FOR PRODUCTION USE")
    app.run(host='0.0.0.0', port=5000, debug=False, threaded=True)
