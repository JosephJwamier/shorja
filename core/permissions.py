from rest_framework import permissions


def staff_may(user, codename):
    """A staff member whose groups grant core.<codename>, or a superuser.
    `is_staff` alone opens the admin login, not what is behind it: a
    content moderator read every order, address and withdrawal through the
    API while the admin console showed them only reports."""
    return bool(user and getattr(user, 'is_authenticated', False) and user.is_active
                and user.is_staff and user.has_perm('core.' + codename))


def staff_permission(codename):
    """A DRF permission class for staff_may(codename)."""
    class StaffMay(permissions.BasePermission):
        message = 'ليست لديك صلاحية هذا الإجراء'

        def has_permission(self, request, view):
            return staff_may(request.user, codename)
    StaffMay.__name__ = 'StaffMay_%s' % codename
    return StaffMay


class IsOwnerOrReadOnly(permissions.BasePermission):
    """
    Custom permission to only allow owners to edit
    """

    def has_object_permission(self, request, view, obj):
        if request.method in permissions.SAFE_METHODS:
            return True

        # Check if object has owner attribute
        if hasattr(obj, 'owner'):
            return obj.owner == request.user

        # For User objects
        return obj == request.user


class IsParticipantOrReadOnly(permissions.BasePermission):
    """
    Custom permission for chat participants
    """

    def has_object_permission(self, request, view, obj):
        if request.method in permissions.SAFE_METHODS:
            return obj.buyer == request.user or obj.seller == request.user

        return obj.buyer == request.user or obj.seller == request.user


class IsStoreOwner(permissions.BasePermission):
    """
    Only authenticated users with an active store may act; object-level
    checks that the target's store belongs to the requesting user.
    """
    message = 'يلزمك متجر مفعّل'

    def has_permission(self, request, view):
        if not request.user or not request.user.is_authenticated:
            return False
        store = getattr(request.user, 'store', None)
        return store is not None and store.is_active

    def has_object_permission(self, request, view, obj):
        from .models import UserStore
        store = obj if isinstance(obj, UserStore) else getattr(obj, 'store', None)
        return store is not None and store.user_id == request.user.id