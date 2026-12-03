import json
from urllib.parse import unquote


CONSENT_COOKIE_NAME = "szlg_cookie_consent"
CONSENT_REVISION = 2
PROMPT_DEVICE_COOKIE_NAME = "szlg_prompt_device"


def consented_categories(cookie_value: str | None) -> set[str]:
    """Return categories from a current CookieConsent cookie, failing closed."""
    if not cookie_value or len(cookie_value) > 8192:
        return set()

    try:
        payload = json.loads(unquote(cookie_value))
    except (TypeError, ValueError):
        return set()

    if not isinstance(payload, dict):
        return set()
    revision = payload.get("revision")
    categories = payload.get("categories")
    if (
        not isinstance(revision, int)
        or revision < CONSENT_REVISION
        or not isinstance(categories, list)
    ):
        return set()

    return {category for category in categories if isinstance(category, str)}


def has_cookie_consent(request, category: str) -> bool:
    return category in consented_categories(
        request.COOKIES.get(CONSENT_COOKIE_NAME)
    )


class CookieConsentCleanupMiddleware:
    """Remove the optional passkey-prompt cookie after consent is absent/revoked."""

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        response = self.get_response(request)
        if (
            PROMPT_DEVICE_COOKIE_NAME in request.COOKIES
            and not has_cookie_consent(request, "convenience")
        ):
            response.delete_cookie(
                PROMPT_DEVICE_COOKIE_NAME,
                path="/",
                samesite="Lax",
            )
        return response
