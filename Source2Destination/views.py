import os
from django.shortcuts import render, redirect
from django.http import Http404, JsonResponse
from django.template.loader import get_template
from django.template import TemplateDoesNotExist
from django.contrib.auth import authenticate, login as auth_login, logout as auth_logout
from django.contrib.auth.models import User
from django.utils.http import url_has_allowed_host_and_scheme
from .middleware import is_user_authorized_for_path


def get_role_dashboard_url(user):
    """Return the first portal the authenticated account can access."""
    for role in ('super-admin', 'franchise', 'school-admin'):
        path = f'/{role}/dashboard.html'
        if is_user_authorized_for_path(user, path):
            return path
    return None


def login_view(request):
    """
    Unified Single Sign-In Portal for all roles:
    1. Super Admin (Django superuser) -> /super-admin/dashboard.html
    2. Franchise Admin (user: franchise, pass: 12345) -> /franchise/dashboard.html
    3. School Admin (user: school, pass: 12345) -> /school-admin/dashboard.html
    """
    # If user is already authenticated on GET, verify their authorization for next_url
    if request.user.is_authenticated and request.method == 'GET':
        next_url = request.GET.get('next')
        if next_url and next_url.startswith('/') and next_url != '/' and url_has_allowed_host_and_scheme(
            next_url, allowed_hosts={request.get_host()}, require_https=request.is_secure(),
        ):
            if is_user_authorized_for_path(request.user, next_url):
                return redirect(next_url)
            else:
                # Active session does not match requested portal — log out and force login
                auth_logout(request)
        else:
            dashboard = get_role_dashboard_url(request.user)
            if dashboard:
                return redirect(dashboard)
            auth_logout(request)

    error = None
    login_val = ''

    if request.method == 'POST':
        login_val = (request.POST.get('username') or request.POST.get('email') or '').strip()
        password = request.POST.get('password', '')

        user = None
        if login_val and password:
            # 1. Direct authentication with provided username
            user = authenticate(request, username=login_val, password=password)

            # 2. Try email match if not authenticated and contains @
            if user is None and '@' in login_val:
                matching_user = User.objects.filter(email__iexact=login_val).first()
                if matching_user:
                    user = authenticate(request, username=matching_user.username, password=password)

            # 3. Try case-insensitive username match
            if user is None:
                matching_user = User.objects.filter(username__iexact=login_val).first()
                if matching_user:
                    user = authenticate(request, username=matching_user.username, password=password)

        dashboard = get_role_dashboard_url(user)
        if dashboard:
            auth_login(request, user)

            next_url = request.POST.get('next') or request.GET.get('next')
            if next_url and next_url.startswith('/') and next_url != '/' and url_has_allowed_host_and_scheme(
                next_url, allowed_hosts={request.get_host()}, require_https=request.is_secure(),
            ):
                if is_user_authorized_for_path(user, next_url):
                    dest_url = next_url
                else:
                    dest_url = dashboard
            else:
                dest_url = dashboard

            is_ajax = (
                request.headers.get('x-requested-with') == 'XMLHttpRequest' or
                'application/json' in request.headers.get('Accept', '') or
                request.content_type == 'application/json'
            )
            if is_ajax:
                return JsonResponse({'success': True, 'redirect_url': dest_url})
            return redirect(dest_url)
        else:
            error = "This account has no active portal assignment." if user else "Invalid username or password."
            is_ajax = (
                request.headers.get('x-requested-with') == 'XMLHttpRequest' or
                'application/json' in request.headers.get('Accept', '') or
                request.content_type == 'application/json'
            )
            if is_ajax:
                return JsonResponse({'success': False, 'error': error}, status=400)

    context = {
        'error': error,
        'login_val': login_val,
        'next': request.GET.get('next', ''),
    }
    return render(request, 'index.html', context)


def logout_view(request):
    """Log out authenticated user and return to the unified login page."""
    auth_logout(request)
    return redirect('source2destination:login')


def index(request):
    """Entrypoint alias pointing to unified login_view."""
    return login_view(request)


def render_template_page(request, path):
    """
    Render any template dynamically by relative path,
    e.g. super-admin/dashboard.html, auth/login.html, etc.
    """
    # If legacy login requested, redirect to single login page
    clean_path = os.path.normpath(path).replace('\\', '/').strip('/')
    if clean_path in ('auth/login', 'auth/login.html', 'login', 'login.html'):
        return redirect('source2destination:login')

    if clean_path.startswith('..') or clean_path.startswith('/'):
        raise Http404("Invalid template path")

    # Strict portal isolation check:
    for portal_prefix in ('super-admin', 'franchise', 'school-admin'):
        if clean_path.startswith(portal_prefix):
            full_path = f"/{clean_path}"
            if not request.user.is_authenticated:
                return redirect(f"/?next={full_path}")
            if not is_user_authorized_for_path(request.user, full_path):
                auth_logout(request)
                return redirect(f"/?next={full_path}")

    candidates = []
    if clean_path.endswith('.html'):
        candidates.append(clean_path)
    else:
        candidates.extend([
            f"{clean_path}.html",
            f"{clean_path}/index.html",
            clean_path,
        ])

    for template_name in candidates:
        try:
            get_template(template_name)
            return render(request, template_name)
        except (TemplateDoesNotExist, PermissionError):
            continue

    raise Http404(f"Template '{clean_path}' not found")
