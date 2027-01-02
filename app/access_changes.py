"""Counts the changes to who may read what, so that open streams notice them.

A stream of a game stays open for hours. Looking its viewer up before every
frame would cost one query per open page and tick, all at the same moment. It
compares this number instead, and looks the viewer up only when it has moved.

The number goes up after the commit of any change, wherever it was made, to a
group membership, to a team's token, or to the role, the state or the sessions
of an account. It lives in this process, as the streams do. What another
process changes, for example an import script, is not counted; streams look
their viewer up once in a while for that. Nor are bulk statements such as
update(User), so change these rows through their objects.
"""

import threading

from sqlalchemy import event, inspect

from .models import KothTeam, StudentGroupMember, User, db

# What a change has to touch. A game's tick writes the score of every team.
_WATCHED = {
    StudentGroupMember: ('group_id', 'user_id'),
    KothTeam: ('student_group_id', 'submission_token'),
    User: ('is_admin', 'disabled', 'session_version'),
}
_PENDING = 'access_changed'

_lock = threading.Lock()
_count = 0


def count() -> int:
    """Read it before you look a viewer up: a change during the lookup then
    still makes a difference."""
    return _count


def _changes_access(session, item) -> bool:
    watched = _WATCHED.get(type(item))
    if watched is None:
        return False
    if item in session.deleted:
        return True
    if item in session.new:
        # Nobody has a stream open under an account that is only being made.
        return not isinstance(item, User)
    attributes = inspect(item).attrs
    return any(attributes[name].history.has_changes() for name in watched)


# Before the flush, because afterwards a column that was set to an expression,
# such as `session_version + 1`, no longer says that it has changed. And after
# it, because a row that loses its parent is only marked as deleted in the flush.
@event.listens_for(db.session, 'before_flush')
@event.listens_for(db.session, 'after_flush')
def _remember(session, *_):
    if any(_changes_access(session, item)
           for item in (*session.new, *session.dirty, *session.deleted)):
        session.info[_PENDING] = True


@event.listens_for(db.session, 'after_commit')
def _tell(session):
    global _count
    if session.info.pop(_PENDING, False):
        with _lock:
            _count += 1
