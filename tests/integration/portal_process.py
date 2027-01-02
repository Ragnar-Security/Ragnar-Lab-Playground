"""The portal as a process of its own, for test_whole_portal.py, which kills it in
the middle of its work and starts it again.

It is what an operator runs, with settings in the environment and with its
background tasks. Only two things are different: it looks every second at what it
otherwise looks at once a minute or less, and AWS is a pretend one.

    python -m tests.integration.portal_process <port>             like run.py
    gunicorn 'tests.integration.portal_process:production()'      like production
"""

import sys
import time


class _HurriedTime:
    """The module `time`, whose sleep() lasts a second at most."""

    def __getattr__(self, name):
        return getattr(time, name)

    @staticmethod
    def sleep(seconds):
        time.sleep(min(seconds, 1))


def _prepare():
    from app import backend_health, lab_jobs, launch_claims, tasks
    from app.backends import register_backend_factory
    from tests.preview.scenarios.seed import PreviewBackend

    tasks.time = _HurriedTime()
    lab_jobs.SETTLE_SECONDS = 1
    launch_claims.SETTLE_SECONDS = 3
    backend_health.UP_SECONDS = backend_health.DOWN_RETRY_SECONDS = 1
    cloud = PreviewBackend('aws')
    register_backend_factory('aws', lambda: cloud)


def production():
    """What gunicorn serves, with the portal's own gunicorn.conf.py."""
    _prepare()
    from run_prod import app
    return app


def main():
    _prepare()
    from werkzeug.serving import make_server
    from app import create_app
    from app.tasks import initialize_vm_monitoring
    from run import start_background_tasks

    app = create_app()
    initialize_vm_monitoring(app)
    start_background_tasks(app)
    make_server('127.0.0.1', int(sys.argv[1]), app, threaded=True).serve_forever()


if __name__ == '__main__':
    main()
