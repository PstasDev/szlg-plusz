"""Read-only API of public school roles for connected applications.

No user grant is needed: staff mark a role public, and only its current holders
are returned, never the members of its group.
"""

import base64
import binascii
from urllib.parse import unquote_plus

from django.http import JsonResponse
from django.utils.cache import patch_vary_headers
from django.views import View
from django_ratelimit.core import is_ratelimited
from oauth2_provider.models import get_application_model
from oauth2_provider.views.mixins import OAuthLibMixin

from .models import InstitutionalRole
from .oauth import SZLGPlusOAuth2Validator

CACHE_SECONDS = 300
RATE_LIMIT = "120/m"


def _authenticates_confidential_client(credentials: str) -> bool:
    try:
        decoded = base64.b64decode(credentials, validate=True).decode()
    except (binascii.Error, ValueError):
        return False
    client_id, separator, secret = decoded.partition(":")
    if not separator or not secret:
        return False
    Application = get_application_model()
    application = Application.objects.filter(
        client_id=unquote_plus(client_id),
        client_type=Application.CLIENT_CONFIDENTIAL,
    ).first()
    return application is not None and SZLGPlusOAuth2Validator()._check_secret(
        unquote_plus(secret), application.client_secret
    )


class ApplicationAPIView(OAuthLibMixin, View):
    """Accepts a confidential client's credentials or any signed-in user's access token.

    Credentials are read only from the Authorization header, so they cannot end
    up in URLs, and a session cookie alone is not enough.
    """

    http_method_names = ["get", "head", "options"]

    def _is_authenticated(self, request) -> bool:
        scheme, _, credentials = request.headers.get("Authorization", "").partition(" ")
        if scheme.lower() == "basic":
            return _authenticates_confidential_client(credentials.strip())
        if scheme.lower() == "bearer":
            valid, oauth_request = self.verify_request(request)
            user = getattr(oauth_request, "user", None)
            return bool(valid and user is not None and user.is_active)
        return False

    def dispatch(self, request, *args, **kwargs):
        if request.method == "OPTIONS":
            return super().dispatch(request, *args, **kwargs)
        if is_ratelimited(
            request,
            group="application-api",
            key="header:authorization",
            rate=RATE_LIMIT,
            increment=True,
        ):
            response = JsonResponse({"error": "rate_limited"}, status=429)
            response["Retry-After"] = "60"
        elif not self._is_authenticated(request):
            response = JsonResponse({"error": "unauthorized"}, status=401)
            response["WWW-Authenticate"] = 'Basic realm="SZLG+", Bearer realm="SZLG+"'
        else:
            response = super().dispatch(request, *args, **kwargs)
        if response.status_code == 200:
            response["Cache-Control"] = f"private, max-age={CACHE_SECONDS}"
        else:
            response["Cache-Control"] = "no-store"
        patch_vary_headers(response, ["Authorization"])
        return response


def _public_roles():
    return InstitutionalRole.objects.filter(is_public=True).select_related("group")


def _serialize_role(role) -> dict:
    return {
        "key": role.directory_key,
        "name": role.name,
        "description": role.description,
        "group": (
            {"key": role.group.directory_key, "name": role.group.name}
            if role.group_id
            else None
        ),
        "holders": [
            {
                "name": user.get_full_name(),
                "email": user.email if user.has_school_domain_email else None,
            }
            for user in role.current_holders()
            .filter(is_active=True)
            .order_by("last_name", "first_name", "pk")
        ],
    }


class PublicRoleListView(ApplicationAPIView):
    def get(self, request):
        roles = _public_roles()
        if group_key := request.GET.get("group"):
            roles = roles.filter(group__slug=group_key.removeprefix("manual-"))
        return JsonResponse({"roles": [_serialize_role(role) for role in roles]})


class PublicRoleDetailView(ApplicationAPIView):
    def get(self, request, key):
        role = next((role for role in _public_roles() if role.directory_key == key), None)
        if role is None:
            return JsonResponse({"error": "not_found"}, status=404)
        return JsonResponse(_serialize_role(role))
