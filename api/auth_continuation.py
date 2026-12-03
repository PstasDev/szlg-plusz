"""Safe, short-lived return destinations for multi-step authentication flows."""

from datetime import timedelta

from django.utils import timezone
from django.utils.http import url_has_allowed_host_and_scheme

AUTH_CONTINUATION_SESSION_KEY = "auth_continuation"
AUTH_CONTINUATION_MAX_AGE = timedelta(days=3)
AUTH_CONTINUATION_MAX_LENGTH = 8192


def safe_local_next_url(request, value):
    """Return a same-site next URL, or ``None`` for an unsafe/empty value."""
    if (
        not isinstance(value, str)
        or not value
        or len(value) > AUTH_CONTINUATION_MAX_LENGTH
        or not url_has_allowed_host_and_scheme(
            value,
            allowed_hosts={request.get_host()},
            require_https=request.is_secure(),
        )
    ):
        return None
    return value


def remember_auth_continuation(request, value):
    """Store a validated same-site destination for the current auth journey."""
    safe_url = safe_local_next_url(request, value)
    if safe_url is None:
        request.session.pop(AUTH_CONTINUATION_SESSION_KEY, None)
        return None

    request.session[AUTH_CONTINUATION_SESSION_KEY] = {
        "url": safe_url,
        "expires_at": int((timezone.now() + AUTH_CONTINUATION_MAX_AGE).timestamp()),
    }
    return safe_url


def get_auth_continuation(request):
    """Load a still-valid destination, rechecking it against this request host."""
    stored = request.session.get(AUTH_CONTINUATION_SESSION_KEY)
    if not isinstance(stored, dict):
        request.session.pop(AUTH_CONTINUATION_SESSION_KEY, None)
        return None

    expires_at = stored.get("expires_at")
    if (
        not isinstance(expires_at, int)
        or expires_at <= int(timezone.now().timestamp())
    ):
        request.session.pop(AUTH_CONTINUATION_SESSION_KEY, None)
        return None

    safe_url = safe_local_next_url(request, stored.get("url"))
    if safe_url is None:
        request.session.pop(AUTH_CONTINUATION_SESSION_KEY, None)
        return None
    return safe_url


def resolve_auth_continuation(request, value=None):
    """Use a supplied next URL or the active session continuation."""
    if value not in (None, ""):
        return remember_auth_continuation(request, value)
    return get_auth_continuation(request)


def clear_auth_continuation(request):
    request.session.pop(AUTH_CONTINUATION_SESSION_KEY, None)
