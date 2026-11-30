"""Staff accounts in tests get the permissions their job needs, as on the
server: `is_staff` alone opens nothing (core.permissions.staff_may)."""
from django.contrib.auth.models import Permission


def grant(user, *codenames):
    user.user_permissions.add(*Permission.objects.filter(
        content_type__app_label='core', codename__in=codenames))
    # has_perm caches on the instance; a fresh read sees the new rows.
    for attr in ('_perm_cache', '_user_perm_cache', '_group_perm_cache'):
        if hasattr(user, attr):
            delattr(user, attr)
    return user
