"""Which deployment groups a user may see on the launch page and deploy.

The launch listing (/templates) and /create both ask LabAccess, so a lab a
student cannot see is also a lab they cannot deploy by posting its name.

A student, and an anonymous visitor, may use a group only when all of these
hold:

- it is enabled;
- it is not admin_only: staff deploy those, onto a student group or onto their
  own networks;
- it is unrestricted, or assigned to them. A group is unrestricted until the
  first StudentLabAssignment row names it; from then on only the assigned
  students may use it;
- it is not group-mode, or they belong to a student group;
- it is not a KoTH arena: games are deployed from the KoTH admin pages, and an
  arena's boxes must not run as anyone's personal lab.

Admins may use every group. The listing still shows only enabled ones.

Nobody may use a group whose display name another group repeats, ignoring
case, until the catalog is fixed: a name must never pick one of two labs.

Assignments restrict launching only. A lab already running stays with its
owners when it is hidden later, so they can still extend and destroy it.
"""

from .models import db, StudentGroupMember, StudentLabAssignment
from .template_manager import (
    ambiguous_display_names, get_group_mode, is_admin_only, is_ambiguous,
)


class LabAccess:
    """One user's access to the deployment groups of one catalog.

    A non-admin's database lookups all run here, whatever is asked later, so
    a refusal does the same database work for a hidden lab as for a name
    that does not exist. Assignment names are compared in Python, exactly:
    MySQL's collations would match names that differ only in case.
    """

    def __init__(self, user, config):
        self.user = user
        self.is_admin = bool(user is not None and user.is_admin)
        self._catalog = config.get('deployment_groups', []) or []
        self._ambiguous = ambiguous_display_names(config)
        self._restricted_names = set()
        self._assigned_names = set()
        self._in_a_group = False
        if self.is_admin:
            return
        user_id = user.id if user is not None else None
        rows = db.session.query(StudentLabAssignment.user_id,
                                StudentLabAssignment.deployment_group_name)
        for owner_id, name in rows:
            self._restricted_names.add(name)
            if owner_id == user_id:
                self._assigned_names.add(name)
        if user_id is not None:
            self._in_a_group = StudentGroupMember.query.filter_by(
                user_id=user_id).first() is not None

    def allows(self, group) -> bool:
        """True when this user may see and deploy `group`; None is never allowed."""
        if group is None or is_ambiguous(group, self._ambiguous):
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

    def groups(self):
        """The catalog's groups this user may use, in catalog order."""
        return [group for group in self._catalog if self.allows(group)]

    def resolve(self, display_name):
        """The group this user may use whose display name is exactly
        `display_name`, or None."""
        for group in self.groups():
            if group.get('display_name') == display_name:
                return group
        return None
