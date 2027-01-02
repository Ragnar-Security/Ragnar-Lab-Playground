"""The production entry point starts its background tasks once it is the only
worker, in a process of its own because it patches the standard library."""

import subprocess
import sys
from pathlib import Path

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
app.tasks.check_and_destroy_expired_vms = lambda app: said.append('expiry')
time.sleep = lambda seconds: waits.append(seconds) or gevent.sleep(0.05)
import run_prod
run_prod.start_background_tasks(run_prod.app)
# The portal serves already, and nothing runs yet.
assert len(tries) < 3 and said == [], (tries, said)
gevent.sleep(1)
assert len(tries) == 3 and said == ['supervisor', 'expiry'], (tries, said)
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
