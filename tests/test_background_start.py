"""The production entry point starts its background tasks once it is the only
worker, in a process of its own because it patches the standard library."""

import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent

START = """
from gevent import monkey
monkey.patch_all()
import fcntl, gevent, time
from types import SimpleNamespace
import app, app.lab_jobs, app.tasks

said, tries, waits = [], [], []

def flock(handle, how):
    assert how == fcntl.LOCK_EX | fcntl.LOCK_NB
    tries.append(how)
    if len(tries) < 3:
        raise BlockingIOError('an old worker has it')

fcntl.flock = flock
app.create_app = lambda: SimpleNamespace(config={})
app.tasks.initialize_vm_monitoring = lambda app: None
app.lab_jobs.start_supervisor = lambda app: said.append('supervisor')
app.tasks.resume_koth = lambda app: said.append('games')
app.tasks.check_and_destroy_expired_vms = lambda app: said.append('expiry')
time.sleep = lambda seconds: waits.append(seconds) or gevent.sleep(0.05)
import run_prod
run_prod.start_background_tasks(run_prod.app)
# The portal serves already, and nothing runs yet.
assert len(tries) < 3 and said == [], (tries, said)
gevent.sleep(1)
assert len(tries) == 3 and said == ['supervisor', 'games', 'expiry'], (tries, said)
assert waits == [run_prod.LOCK_RETRY_SECONDS] * 2
assert not run_prod.app.config['_worker_lock_file'].closed
print('as expected')
"""


# Catches a new worker that gives up because the old one is still shutting down:
# nothing would expire, and no lab could be launched, until the next restart.
def test_a_worker_waits_until_the_old_one_has_ended():
    done = subprocess.run([sys.executable, '-c', START], cwd=ROOT, capture_output=True, text=True,
                          encoding='utf-8', timeout=60)
    assert done.stdout.strip() == 'as expected', done.stderr


DIE = """
from gevent import monkey
monkey.patch_all()
import fcntl, gevent, threading
from types import SimpleNamespace
import app, app.lab_jobs, app.tasks

def no_thread(*_about):
    raise RuntimeError("can't start new thread")

app.create_app = lambda: SimpleNamespace(config={}, extensions={})
app.tasks.initialize_vm_monitoring = lambda app: None
FAILURE
import run_prod
gevent.sleep(5)
print('it lives on')
"""


# Catches a worker that keeps the lock and answers every launch with "try again
# in a minute" until somebody restarts the portal.
@pytest.mark.parametrize('failure', [
    'fcntl.flock = lambda *_about: None; app.lab_jobs.start_supervisor = no_thread',
    'fcntl.flock = None'])
def test_a_worker_that_cannot_supervise_its_jobs_ends(failure):
    done = subprocess.run([sys.executable, '-c', DIE.replace('FAILURE', failure)], cwd=ROOT,
                          capture_output=True, text=True, encoding='utf-8', timeout=60)
    # Gunicorn starts another one, but gives up after a 3 or a 4.
    assert (done.returncode, done.stdout) == (1, ''), done.stderr
