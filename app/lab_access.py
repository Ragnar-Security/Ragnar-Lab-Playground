"""Which deployment groups a user may see on the launch page and deploy.

The launch listing (/templates) and /create both ask LabAccess, so a lab a
student cannot see is also a lab they cannot deploy by posting its name.

A student, and an anonymous visitor, may use a group only when all of these
hold:

- it is enabled;
- it is not admin_only: staff deploy those onto a student group;
- it is unrestricted, or assigned to them. A group is unrestricted until the
  first StudentLabAssignment row names it; from then on only the assigned
  students may use it;
- it is not group-mode, or they belong to a student group;
- it is not a KoTH arena: games are deployed from the KoTH admin pages, and an
  arena's boxes must not run as anyone's personal lab.

Admins may use every group. The listing still shows only enabled ones.
"""

from functools import cached_property

from .models import db, StudentGroupMember, StudentLabAssignment
from .template_manager import get_group_mode, is_admin_only


class LabAccess:
    """One user's access to deployment groups.

    Database lookups run at most once each, and only when a group gets past
    the catalog checks.
    """

    def __init__(self, user):
        self.user = user
        self.is_admin = bool(user is not None and user.is_admin)

    @cached_property
    def _restricted_names(self):
        rows = db.session.query(StudentLabAssignment.deployment_group_name).distinct()
        return {name for (name,) in rows}

    @cached_property
    def _assigned_names(self):
        if self.user is None:
            return set()
        rows = StudentLabAssignment.query.filter_by(user_id=self.user.id)
        return {row.deployment_group_name for row in rows}

    @cached_property
    def _in_a_group(self):
        if self.user is None:
            return False
        return StudentGroupMember.query.filter_by(user_id=self.user.id).first() is not None

    def allows(self, group) -> bool:
        """True when this user may see and deploy `group`; None is never allowed."""
        if group is None:
            return False
        if self.is_admin:
            return True
        if not group.get('enabled', False):
            return False
        if is_admin_only(group) or group.get('koth_mode'):
            return False
        name = group.get('display_name')
        if name in self._restricted_names and name not in self._assigned_names:
            return False
        if get_group_mode(group) and not self._in_a_group:
            return False
        return True
