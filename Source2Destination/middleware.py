import re
from django.core.exceptions import PermissionDenied
from django.shortcuts import redirect
from django.urls import reverse
from django.contrib.auth import logout as auth_logout

from .access import active_franchise, active_school_profile, headquarters_user
from .headquarters_permissions import HEADQUARTERS_MODULES, can_access_headquarters_module


def is_user_authorized_for_path(user, path):
    """
    Strict portal isolation validator:
    - /super-admin/ -> Super Admin (superuser / admin) ONLY
    - /franchise/   -> Franchise Partner (franchise) ONLY
    - /school-admin/-> School Admin (school / SchoolAdminProfile) ONLY
    Returns True if user is authorized for the given path, False otherwise.
    """
    if not user or not user.is_authenticated or not user.is_active:
        return False
    if path.startswith('/super-admin'):
        return headquarters_user(user)
    if path.startswith('/franchise'):
        return not headquarters_user(user) and active_franchise(user) is not None
    if path.startswith('/school-admin'):
        return not headquarters_user(user) and active_school_profile(user) is not None
    return True


class RoleAccessMiddleware:
    """
    Unified Institutional Authentication & Role-Based Access Control (RBAC) Middleware.
    Enforces that protected portal routes are guarded by authenticated sessions:
    - Super Admin routes (/super-admin/...) require Superuser / Global HQ privileges.
    - Franchise routes (/franchise/...) require Franchise Partner privileges.
    - School Admin routes (/school-admin/...) require School Administrator privileges.
    
    Strict Isolation Guarantee:
    - Unauthenticated attempts are safely redirected to the single sign-in page.
    - Simply changing the URL in the address bar to another dashboard will NOT allow login.
    - Any attempt to access a dashboard without the matching authenticated credentials
      immediately invalidates/logs out the mismatched session and forces the user to
      authenticate with that dashboard's specific ID and password.
    """

    EXEMPT_PREFIXES = (
        '/static/',
        '/media/',
        '/admin/',
        '/api/',
        '/favicon.ico',
    )

    EXEMPT_EXACT = (
        '/',
        '/index.html',
        '/login/',
        '/login.html',
        '/logout/',
        '/auth/login.html',
        '/auth/logout/',
    )

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        path = request.path
        if path.startswith('/admin/') and request.user.is_authenticated and not request.user.is_superuser:
            raise PermissionDenied('Django administration is reserved for Super Admin accounts.')

        # Check exemptions
        if path in self.EXEMPT_EXACT or any(path.startswith(prefix) for prefix in self.EXEMPT_PREFIXES):
            return self.get_response(request)

        # Protect portals: /super-admin/, /franchise/, /school-admin/
        is_super = path.startswith('/super-admin')
        is_franchise = path.startswith('/franchise')
        is_school = path.startswith('/school-admin')

        if is_super or is_franchise or is_school:
            if not request.user.is_authenticated:
                return redirect(f"/?next={path}")

            # Strict portal authentication check:
            # If the user is authenticated but DOES NOT have the credentials for this portal,
            # changing the URL will NOT grant access. Log them out and require ID + password.
            if not is_user_authorized_for_path(request.user, path):
                auth_logout(request)
                return redirect(f"/?next={path}")

        elif not request.user.is_authenticated:
            # Any other protected route outside exemptions requires authentication
            return redirect(f"/?next={path}")

        return self.get_response(request)

    def process_view(self, request, view_func, view_args, view_kwargs):
        if not request.path.startswith('/super-admin/') or request.user.is_superuser:
            return None
        if request.resolver_match.url_name == 'super_admin_page':
            raise PermissionDenied('This headquarters page is restricted.')
        if not request.user.is_staff:
            return None
        request.hq_navigation = [
            module for module in HEADQUARTERS_MODULES if can_access_headquarters_module(request.user, module.key)
        ]
        path = request.path.removeprefix('/super-admin/')
        if path in ('', 'dashboard.html'):
            return None
        if path == 'settings/roles.html':
            raise PermissionDenied('Only Super Admin accounts can manage roles.')
        key = path.split('/', 1)[0]
        if path == 'settings/audit-logs.html':
            key = 'audit'
        write = request.method not in ('GET', 'HEAD', 'OPTIONS')
        if path.endswith(('/add.html', '/edit.html', '/create.html', '/create-plan.html', '/register.html')):
            write = True
        if not can_access_headquarters_module(request.user, key, write):
            raise PermissionDenied('Your headquarters role does not allow this action.')
