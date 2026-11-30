from functools import wraps
import json

from django.conf import settings
from django.contrib.auth.views import redirect_to_login
from django.http import HttpResponse, HttpResponseForbidden
from django.shortcuts import redirect, resolve_url


def _is_htmx(request):
    return bool(getattr(request, 'htmx', False) or request.headers.get('HX-Request') == 'true')


def _unauthenticated_response(request):
    login_redirect = redirect_to_login(request.get_full_path(), resolve_url(settings.LOGIN_URL))
    if _is_htmx(request):
        response = HttpResponse(status=401)
        response['HX-Redirect'] = login_redirect.url
        return response
    return login_redirect


def _forbidden_htmx(message):
    response = HttpResponseForbidden(message)
    response['HX-Toast'] = json.dumps({'type': 'error', 'text': message}, ensure_ascii=True)
    return response


def editor_required(view_func):
    """Réservé aux éditeurs et admins. Redirige les lecteurs (ou 403 en HTMX)."""
    @wraps(view_func)
    def wrapper(request, *args, **kwargs):
        if not request.user.is_authenticated:
            return _unauthenticated_response(request)
        if not request.user.is_editor:
            if _is_htmx(request):
                return _forbidden_htmx("Action réservée aux éditeurs.")
            return redirect('academics:student_list')
        return view_func(request, *args, **kwargs)
    return wrapper


def admin_required(view_func):
    """Réservé aux admins uniquement. Redirige les autres (ou 403 en HTMX)."""
    @wraps(view_func)
    def wrapper(request, *args, **kwargs):
        if not request.user.is_authenticated:
            return _unauthenticated_response(request)
        if not request.user.is_admin:
            if _is_htmx(request):
                return _forbidden_htmx("Action réservée aux administrateurs.")
            return redirect('academics:student_list')
        return view_func(request, *args, **kwargs)
    return wrapper


# Alias conservé pour compatibilité avec les vues existantes
reader_redirect = editor_required
