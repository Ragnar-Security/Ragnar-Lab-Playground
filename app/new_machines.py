"""Whether machines that were just launched run: each one is asked itself.

The inventory of Proxmox is some seconds old, so it shows a new machine as
switched off, or not at all. A question to the machine itself takes a request of
its own, and when a whole class launches at once, every open page would ask about
every machine. So all lists together ask at most AT_ONCE questions at a time, a
list waits at most SECONDS_PER_LIST for its answers, and an answer serves
everybody for KEEP_SECONDS. What is not known by then is None. It is asked all
the same, so the next list has it.
"""

import logging
import threading
import time
from collections import deque
from typing import Dict, List, Optional

from .backends.base import VMRef
from .vm_provisioning import provider_session

logger = logging.getLogger(__name__)

AT_ONCE = 8
SECONDS_PER_LIST = 2.0
KEEP_SECONDS = 5.0


class _Question:
    def __init__(self, backend, record):
        self.backend = backend
        self.ref = VMRef.from_record(record)
        self.status: Optional[str] = None
        self.answered_at: Optional[float] = None
        self.is_answered = threading.Event()

    def answer(self, status):
        self.status = status
        self.answered_at = time.monotonic()
        self.is_answered.set()

    def is_old(self):
        return (self.answered_at is not None
                and time.monotonic() - self.answered_at > KEEP_SECONDS)


_lock = threading.Lock()
_questions: Dict[tuple, _Question] = {}
_open: 'deque[_Question]' = deque()
_workers = 0


def statuses_of(backend, records) -> List[Optional[str]]:
    """What each machine says about itself, such as 'running' or 'stopped', or
    None if that is not known in time. All are machines of `backend`."""
    global _workers
    deadline = time.monotonic() + SECONDS_PER_LIST
    asked = []
    with _lock:
        for key in [key for key, question in _questions.items() if question.is_old()]:
            del _questions[key]
        for record in records:
            # Numbers are used again, so the time is a part of the key.
            key = (record.id, record.vmid, record.created_at)
            if key not in _questions:
                _questions[key] = _Question(backend, record)
                _open.append(_questions[key])
            asked.append(_questions[key])
        new_workers = min(AT_ONCE - _workers, len(_open))
        _workers += new_workers
    for _ in range(new_workers):
        threading.Thread(target=_work, args=(backend,), daemon=True).start()
    for question in asked:
        question.is_answered.wait(max(0, deadline - time.monotonic()))
    return [question.status for question in asked]


def _work(backend):
    """One connection for many questions, because each connection is a login."""
    try:
        with provider_session(backend):
            _answer_open()
    except Exception as error:
        logger.warning('New machines could not be asked whether they run: %s', error)
        _answer_open(is_silent=True)


def _answer_open(is_silent=False):
    """Answer questions until none is open, which ends this worker."""
    global _workers
    while True:
        with _lock:
            if not _open:
                _workers -= 1
                return
            question = _open.popleft()
        status = None
        if not is_silent:
            try:
                status, _uptime = question.backend.power_state(question.ref)
            except Exception as error:
                logger.warning('Whether VM %s runs is not known: %s', question.ref.vmid, error)
        question.answer(status)
