import hashlib
import json
import logging
import re
import secrets
from datetime import timedelta
from urllib.parse import urlencode, urlsplit

from django.contrib import messages
from django.contrib.auth import authenticate, get_user_model, login, logout
from django.contrib.auth.decorators import login_required
from django.core.signing import BadSignature
from django.db import transaction
from django.http import JsonResponse, QueryDict
from django.shortcuts import redirect, render
from django.urls import reverse
from django.utils import timezone
from django_ratelimit.decorators import ratelimit
from django.views.decorators.csrf import ensure_csrf_cookie
from django.views.decorators.http import require_GET, require_http_methods, require_POST
from oauth2_provider.models import get_application_model

from .auth_continuation import (
    clear_auth_continuation,
    resolve_auth_continuation,
    safe_local_next_url,
)
from .cookie_consent import has_cookie_consent
from .models import BrowserAccountToken, GlobalConfig, Passkey, UserPromptState
from .prompt_frequency import should_show_login_prompt
from .privacy import privacy_context
from .student_profile_views import (
    STUDENT_PROFILE_PROMPT_DISMISSED_KEY,
    student_profile_needs_completion,
)
from .webauthn_services import (
    create_authentication_options,
    create_registration_options,
    verify_authentication,
    verify_registration,
)

logger = logging.getLogger(__name__)

PASSKEY_PROMO_SESSION_KEY = "passkey_promo_next"

# Signed cookie listing the users that have a passkey on this browser/device.
DEVICE_COOKIE = "szlg_jelkulcs"
DEVICE_COOKIE_SALT = "szlg.jelkulcs.device"
DEVICE_COOKIE_MAX_AGE = 400 * 24 * 60 * 60
PROMPT_DEVICE_COOKIE = "szlg_prompt_device"
PROMPT_DEVICE_COOKIE_SALT = "szlg.prompt-device"

# A signed, persistent account chooser cookie. It contains IDs only; display
# names and e-mail addresses are loaded from the database when the chooser is
# rendered, so stale profile data is never trusted from the browser.
ACCOUNT_COOKIE = "szlg_accounts"
ACCOUNT_COOKIE_SALT = "szlg.account-chooser"
BROWSER_ACCOUNT_TOKEN_COOKIE_PREFIX = "szlg_login_"
BROWSER_ACCOUNT_TOKEN_COOKIE_PATH = "/login/"
BROWSER_ACCOUNT_TOKEN_SESSION_KEY = "browser_account_token_id"


def _account_cookie_max_age() -> int:
    return GlobalConfig.get_solo().account_chooser_lifetime_days * 24 * 60 * 60


def _account_limit() -> int:
    return GlobalConfig.get_solo().max_remembered_accounts


def _account_token_cookie_name(user_id) -> str | None:
    user_id = str(user_id)
    if not user_id.isdecimal():
        return None
    return f"{BROWSER_ACCOUNT_TOKEN_COOKIE_PREFIX}{user_id}"


def _hash_account_token(raw_token: str) -> str:
    return hashlib.sha256(raw_token.encode("ascii")).hexdigest()


def _device_users(request) -> set[str]:
    raw = request.get_signed_cookie(DEVICE_COOKIE, default="", salt=DEVICE_COOKIE_SALT)
    return {entry for entry in raw.split(",") if entry}


def _remember_device(request, response, user):
    users = _device_users(request) | {str(user.pk)}
    response.set_signed_cookie(
        DEVICE_COOKIE,
        ",".join(sorted(users)),
        salt=DEVICE_COOKIE_SALT,
        max_age=DEVICE_COOKIE_MAX_AGE,
        httponly=True,
        samesite="Lax",
        secure=request.is_secure(),
    )
    return response


def _prompt_device_id(request):
    device_id = request.get_signed_cookie(
        PROMPT_DEVICE_COOKIE,
        default="",
        salt=PROMPT_DEVICE_COOKIE_SALT,
        max_age=DEVICE_COOKIE_MAX_AGE,
    )
    if isinstance(device_id, str) and re.fullmatch(r"[A-Za-z0-9_-]{20,64}", device_id):
        return device_id, False
    return secrets.token_urlsafe(24), True


def _remember_prompt_device(request, response, device_id):
    response.set_signed_cookie(
        PROMPT_DEVICE_COOKIE,
        device_id,
        salt=PROMPT_DEVICE_COOKIE_SALT,
        max_age=DEVICE_COOKIE_MAX_AGE,
        httponly=True,
        samesite="Lax",
        secure=request.is_secure(),
    )
    return response


def _remembered_user_ids(request) -> list[str]:
    try:
        raw = request.get_signed_cookie(
            ACCOUNT_COOKIE,
            default="[]",
            salt=ACCOUNT_COOKIE_SALT,
            max_age=_account_cookie_max_age(),
        )
        values = json.loads(raw)
    except (BadSignature, TypeError, ValueError):
        return []
    if not isinstance(values, list):
        return []
    ids = [
        str(value)
        for value in values
        if isinstance(value, (str, int)) and str(value).isdecimal()
    ]
    return list(dict.fromkeys(ids))[: _account_limit()]


def _remembered_accounts(request) -> list:
    ids = _remembered_user_ids(request)
    if not ids:
        return []
    users = get_user_model().objects.filter(pk__in=ids, is_active=True)
    by_id = {str(user.pk): user for user in users}
    return [by_id[user_id] for user_id in ids if user_id in by_id]


def _set_remembered_user_ids(request, response, user_ids):
    normalized_ids = list(
        dict.fromkeys(
            str(user_id)
            for user_id in user_ids
            if isinstance(user_id, (str, int)) and str(user_id).isdecimal()
        )
    )[: _account_limit()]
    if not normalized_ids:
        response.delete_cookie(ACCOUNT_COOKIE, path="/", samesite="Lax")
        return response
    response.set_signed_cookie(
        ACCOUNT_COOKIE,
        json.dumps(normalized_ids, separators=(",", ":")),
        salt=ACCOUNT_COOKIE_SALT,
        max_age=_account_cookie_max_age(),
        httponly=True,
        samesite="Lax",
        secure=request.is_secure(),
    )
    return response


def _remember_account(request, response, user):
    ids = [str(user.pk)] + [
        user_id for user_id in _remembered_user_ids(request) if user_id != str(user.pk)
    ]
    max_accounts = _account_limit()
    retained_ids = ids[:max_accounts]
    for evicted_id in ids[max_accounts:]:
        response = _revoke_browser_account_cookie(request, response, evicted_id)
    return _set_remembered_user_ids(request, response, retained_ids)


def _revoke_browser_account_cookie(request, response, user_id):
    cookie_name = _account_token_cookie_name(user_id)
    raw_token = request.COOKIES.get(cookie_name) if cookie_name else None
    if raw_token and re.fullmatch(r"[A-Za-z0-9_-]{40,100}", raw_token):
        BrowserAccountToken.objects.filter(
            user_id=user_id,
            token_hash=_hash_account_token(raw_token),
        ).delete()
    if cookie_name:
        response.delete_cookie(
            cookie_name,
            path=BROWSER_ACCOUNT_TOKEN_COOKIE_PATH,
            samesite="Lax",
        )
    return response


def _browser_account_token(request, user, *, for_update=False):
    cookie_name = _account_token_cookie_name(user.pk)
    raw_token = request.COOKIES.get(cookie_name) if cookie_name else None
    if not raw_token or not re.fullmatch(r"[A-Za-z0-9_-]{40,100}", raw_token):
        return None

    tokens = BrowserAccountToken.objects.filter(
        user=user,
        token_hash=_hash_account_token(raw_token),
    )
    if for_update:
        tokens = tokens.select_for_update()
    token = tokens.first()
    if token is None:
        return None

    if (
        not user.is_active
        or token.expires_at <= timezone.now()
        or not secrets.compare_digest(
            token.session_auth_hash,
            user.get_session_auth_hash(),
        )
    ):
        token.delete()
        return None
    return token


def _set_browser_account_token_cookie(request, response, user, raw_token, expires_at):
    cookie_name = _account_token_cookie_name(user.pk)
    remaining = max(1, int((expires_at - timezone.now()).total_seconds()))
    response.set_cookie(
        cookie_name,
        raw_token,
        max_age=remaining,
        path=BROWSER_ACCOUNT_TOKEN_COOKIE_PATH,
        httponly=True,
        samesite="Lax",
        secure=request.is_secure(),
    )
    return response


def _issue_browser_account_token(
    request, response, user, *, bind_to_current_session=True
):
    config = GlobalConfig.get_solo()
    cookie_name = _account_token_cookie_name(user.pk)
    if not cookie_name:
        return response

    existing_raw_token = request.COOKIES.get(cookie_name)
    if existing_raw_token and re.fullmatch(r"[A-Za-z0-9_-]{40,100}", existing_raw_token):
        BrowserAccountToken.objects.filter(
            user=user,
            token_hash=_hash_account_token(existing_raw_token),
        ).delete()

    now = timezone.now()
    BrowserAccountToken.objects.filter(expires_at__lte=now).delete()
    raw_token = secrets.token_urlsafe(32)
    expires_at = now + timedelta(days=config.browser_account_token_lifetime_days)
    token = BrowserAccountToken.objects.create(
        user=user,
        token_hash=_hash_account_token(raw_token),
        session_auth_hash=user.get_session_auth_hash(),
        expires_at=expires_at,
    )
    if bind_to_current_session:
        request.session[BROWSER_ACCOUNT_TOKEN_SESSION_KEY] = str(token.pk)
    return _set_browser_account_token_cookie(request, response, user, raw_token, expires_at)


def _add_account_without_switching(request, response, user):
    """Remember a newly authenticated account while retaining the active login."""
    user.last_login = timezone.now()
    get_user_model().objects.filter(pk=user.pk).update(last_login=user.last_login)
    messages.success(
        request,
        "A fiókot hozzáadtuk ehhez az eszközhöz. A jelenlegi bejelentkezésed nem változott.",
    )
    response = _remember_account(request, response, user)
    return _issue_browser_account_token(
        request,
        response,
        user,
        bind_to_current_session=False,
    )


def _ensure_browser_account_token(request, response, user):
    token = _browser_account_token(request, user)
    if token is not None:
        request.session[BROWSER_ACCOUNT_TOKEN_SESSION_KEY] = str(token.pk)
        return response
    return _issue_browser_account_token(request, response, user)


def _rotate_browser_account_token(request, response, user, token):
    raw_token = secrets.token_urlsafe(32)
    token.token_hash = _hash_account_token(raw_token)
    token.last_used_at = timezone.now()
    token.save(update_fields=["token_hash", "last_used_at"])
    request.session[BROWSER_ACCOUNT_TOKEN_SESSION_KEY] = str(token.pk)
    return _set_browser_account_token_cookie(
        request,
        response,
        user,
        raw_token,
        token.expires_at,
    )


def _remembered_account(request, account_id):
    if not account_id:
        return None
    if (
        request.user.is_authenticated
        and str(request.user.pk) == str(account_id)
    ):
        return request.user
    return next(
        (
            user
            for user in _remembered_accounts(request)
            if str(user.pk) == str(account_id)
        ),
        None,
    )


def _account_chooser_items(request, accounts):
    items = []
    for account in accounts:
        is_current = (
            request.user.is_authenticated
            and str(request.user.pk) == str(account.pk)
        )
        token = _browser_account_token(request, account)
        items.append(
            {
                "user": account,
                "is_current": is_current,
                "is_logged_in": is_current or token is not None,
            }
        )
    return items


def _promo_kind(request, user) -> str | None:
    """Which passkey offer fits this password login, if any.

    "first": the user has no passkey at all. "device": the user has passkeys,
    but this browser/device has not been marked as one that holds one.
    """
    if (
        GlobalConfig.get_solo().passkey_prompt_frequency
        == GlobalConfig.LoginPromptFrequency.NEVER
    ):
        return None
    if not Passkey.objects.filter(user=user).exists():
        return "first"
    if str(user.pk) not in _device_users(request):
        return "device"
    return None


def _safe_next_url(request, value: str | None) -> str:
    return safe_local_next_url(request, value) or reverse("dashboard")


def _auth_next_url(request, value: str | None) -> str:
    return resolve_auth_continuation(request, value) or reverse("dashboard")


def _post_login_destination(
    request, user, next_url: str, *, count_prompt_login=False
) -> str:
    if request.session.get(STUDENT_PROFILE_PROMPT_DISMISSED_KEY) == str(user.pk):
        return next_url
    if not student_profile_needs_completion(user):
        return next_url
    if not should_show_login_prompt(
        user,
        UserPromptState.PromptKind.STUDENT_PROFILE,
        count_login=count_prompt_login,
    ):
        return next_url
    completion_path = reverse("student-profile-completion")
    if urlsplit(next_url).path == completion_path:
        return next_url
    return f"{completion_path}?{urlencode({'next': next_url})}"


def _oauth_application_from_next(next_url: str):
    parsed = urlsplit(next_url)
    if parsed.path != reverse("oauth2_provider:authorize"):
        return None
    client_id = QueryDict(parsed.query).get("client_id")
    if not client_id:
        return None
    return (
        get_application_model()
        .objects.select_related("profile")
        .filter(client_id=client_id)
        .first()
    )


def _json_payload(request) -> dict:
    if len(request.body) > 1_000_000:
        raise ValueError("A kérés túl nagy.")
    try:
        payload = json.loads(request.body or b"{}")
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise ValueError("Érvénytelen kérés.") from exc
    if not isinstance(payload, dict):
        raise ValueError("Érvénytelen kérés.")
    return payload


@ensure_csrf_cookie
@require_GET
def login_page(request):
    next_url = _auth_next_url(request, request.GET.get("next"))
    add_account = request.GET.get("add_account") == "1"
    switch_mode = request.GET.get("switch") == "1"
    requested_account = request.GET.get("account")
    account_flow = add_account or switch_mode or bool(requested_account)
    if request.user.is_authenticated and not account_flow:
        next_url = _post_login_destination(request, request.user, next_url)
        response = _remember_account(request, redirect(next_url), request.user)
        clear_auth_continuation(request)
        return response
    accounts = _remembered_accounts(request)
    if request.user.is_authenticated and all(
        str(account.pk) != str(request.user.pk) for account in accounts
    ):
        accounts.insert(0, request.user)
    selected_account = _remembered_account(request, requested_account)
    if (
        selected_account
        and request.user.is_authenticated
        and str(selected_account.pk) == str(request.user.pk)
    ):
        response = redirect(_post_login_destination(request, request.user, next_url))
        clear_auth_continuation(request)
        return response
    email = request.GET.get("email", "").strip()
    password_step = bool(selected_account) or (
        request.GET.get("step") == "password" and bool(email)
    )
    account_items = _account_chooser_items(request, accounts)
    return render(
        request,
        "auth/login.html",
        {
            "next_url": next_url,
            "email": email,
            "password_step": password_step,
            "authorization_application": _oauth_application_from_next(next_url),
            "remembered_accounts": account_items,
            "selected_account": selected_account,
            "show_account_chooser": bool(account_items)
            and selected_account is None
            and not password_step
            and not add_account,
            "add_account": add_account,
            "switch_mode": switch_mode,
            "confirmed": request.GET.get("confirmed") == "1",
            **privacy_context(),
        },
    )


@require_POST
@ratelimit(key="ip", rate="20/m", method="POST", block=True)
def account_switch_start(request):
    """Persist the current login before switching or adding a browser account."""
    next_url = _auth_next_url(request, request.POST.get("next"))
    add_account = request.POST.get("add_account") == "1"
    chooser_params = {"next": next_url}
    chooser_params["add_account" if add_account else "switch"] = "1"
    chooser_url = f"{reverse('login')}?{urlencode(chooser_params)}"
    if not request.user.is_authenticated:
        return redirect(chooser_url)
    response = redirect(chooser_url)
    response = _remember_account(request, response, request.user)
    return _ensure_browser_account_token(request, response, request.user)


@require_POST
@ratelimit(key="ip", rate="30/m", method="POST", block=True)
def account_switch(request):
    """Switch to a remembered account using its browser-bound token."""
    next_url = _auth_next_url(request, request.POST.get("next"))
    target = _remembered_account(request, request.POST.get("account_id"))
    if target is None:
        return redirect(f"{reverse('login')}?{urlencode({'next': next_url})}")

    if request.user.is_authenticated and str(request.user.pk) == str(target.pk):
        response = redirect(_post_login_destination(request, target, next_url))
        clear_auth_continuation(request)
        return response

    with transaction.atomic():
        token = _browser_account_token(request, target, for_update=True)
        if token is not None:
            last_authenticated_at = target.last_login
            login(request, target, backend="django.contrib.auth.backends.ModelBackend")
            # Django's login signal updates last_login. A remembered-token
            # switch must not make OIDC's auth_time look like a fresh
            # password/passkey authentication.
            if target.last_login != last_authenticated_at:
                get_user_model().objects.filter(pk=target.pk).update(
                    last_login=last_authenticated_at
                )
                target.last_login = last_authenticated_at
            next_url = _post_login_destination(request, target, next_url)
            response = redirect(next_url)
            response = _remember_account(request, response, target)
            clear_auth_continuation(request)
            return _rotate_browser_account_token(request, response, target, token)

    response = redirect(
        f"{reverse('login')}?{urlencode({'account': target.pk, 'next': next_url})}"
    )
    return _revoke_browser_account_cookie(request, response, target.pk)


def _account_chooser_url(next_url: str) -> str:
    return f"{reverse('login')}?{urlencode({'switch': '1', 'next': next_url})}"


@require_POST
@ratelimit(key="ip", rate="30/m", method="POST", block=True)
def remembered_account_logout(request):
    """Sign out one account on this browser without affecting the others."""
    next_url = _auth_next_url(request, request.POST.get("next"))
    account_id = request.POST.get("account_id", "")
    account = _remembered_account(request, account_id)
    if account is None:
        return redirect(f"{reverse('login')}?{urlencode({'next': next_url})}")

    is_current = (
        request.user.is_authenticated
        and str(request.user.pk) == str(account.pk)
    )
    response = redirect(_account_chooser_url(next_url))
    if is_current:
        response = _remember_account(request, response, account)
        token_id = request.session.get(BROWSER_ACCOUNT_TOKEN_SESSION_KEY)
        if token_id:
            BrowserAccountToken.objects.filter(pk=token_id, user=account).delete()
    response = _revoke_browser_account_cookie(request, response, account.pk)
    if is_current:
        logout(request)
    return response


@require_POST
@ratelimit(key="ip", rate="30/m", method="POST", block=True)
def remembered_account_remove(request):
    """Remove an account from this browser and revoke its browser token."""
    next_url = _safe_next_url(request, request.POST.get("next"))
    account_id = request.POST.get("account_id", "")
    if not account_id.isdecimal():
        return redirect(f"{reverse('login')}?{urlencode({'next': next_url})}")

    remembered_ids = _remembered_user_ids(request)
    is_current = (
        request.user.is_authenticated
        and str(request.user.pk) == account_id
    )
    if account_id not in remembered_ids and not is_current:
        return redirect(f"{reverse('login')}?{urlencode({'next': next_url})}")

    response = redirect(_account_chooser_url(next_url))
    if is_current:
        token_id = request.session.get(BROWSER_ACCOUNT_TOKEN_SESSION_KEY)
        if token_id:
            BrowserAccountToken.objects.filter(
                pk=token_id,
                user=request.user,
            ).delete()
        logout(request)

    response = _revoke_browser_account_cookie(request, response, account_id)
    remaining_ids = [user_id for user_id in remembered_ids if user_id != account_id]
    return _set_remembered_user_ids(request, response, remaining_ids)


@require_POST
@ratelimit(key="ip", rate="30/m", method="POST", block=True)
@ratelimit(key="post:email", rate="10/m", method="POST", block=True)
def password_login(request):
    selected_account_id = request.POST.get("account_id", "")
    selected_account = _remembered_account(request, selected_account_id)
    if selected_account_id and selected_account is None:
        user = None
        email = ""
    else:
        email = (
            selected_account.email
            if selected_account
            else request.POST.get("email", "").strip().lower()
        )
        user = authenticate(
            request, email=email, password=request.POST.get("password", "")
        )
    next_url = _auth_next_url(request, request.POST.get("next"))
    if user is None or not user.is_active:
        remembered_accounts = _remembered_accounts(request)
        if request.user.is_authenticated and all(
            str(account.pk) != str(request.user.pk)
            for account in remembered_accounts
        ):
            remembered_accounts.insert(0, request.user)
        return render(
            request,
            "auth/login.html",
            {
                "next_url": next_url,
                "email": email,
                "password_step": not selected_account_id or selected_account is not None,
                "remembered_accounts": _account_chooser_items(
                    request, remembered_accounts
                ),
                "selected_account": selected_account,
                "show_account_chooser": False,
                "add_account": not selected_account and bool(request.POST.get("add_account")),
                "error": "A megadott e-mail-cím vagy jelszó nem megfelelő.",
                **privacy_context(),
            },
                status=401,
            )
    if (
        request.user.is_authenticated
        and request.POST.get("add_account") == "1"
        and str(request.user.pk) != str(user.pk)
    ):
        clear_auth_continuation(request)
        return _add_account_without_switching(
            request,
            redirect(_account_chooser_url(next_url)),
            user,
        )

    login(request, user, backend="django.contrib.auth.backends.ModelBackend")
    next_url = _post_login_destination(
        request, user, next_url, count_prompt_login=True
    )
    clear_auth_continuation(request)
    # Only password logins get here; passkey logins never need the offer.
    promo_kind = _promo_kind(request, user)
    prompt_device_id = None
    set_prompt_device_cookie = False
    show_passkey_offer = False
    if promo_kind:
        remember_prompt_device = has_cookie_consent(request, "convenience")
        if remember_prompt_device:
            prompt_device_id, set_prompt_device_cookie = _prompt_device_id(request)
        show_passkey_offer = should_show_login_prompt(
            user,
            UserPromptState.PromptKind.PASSKEY,
            # Without the optional browser-memory choice, keep prompt
            # frequency only at account scope and do not persist a device ID.
            device_key=prompt_device_id or "",
            count_login=True,
        )
    if show_passkey_offer:
        request.session[PASSKEY_PROMO_SESSION_KEY] = next_url
        response = redirect("passkey-promo")
    else:
        response = redirect(next_url)
    if set_prompt_device_cookie and prompt_device_id:
        _remember_prompt_device(request, response, prompt_device_id)
    response = _remember_account(request, response, user)
    return _issue_browser_account_token(request, response, user)


@require_POST
@ratelimit(key="ip", rate="30/m", method="POST", block=True)
def passkey_login_options(request):
    try:
        payload = _json_payload(request)
        email = payload.get("email", "")
        if not isinstance(email, str):
            raise ValueError("Érvénytelen e-mail-cím.")
        options, challenge_id = create_authentication_options(email)
        return JsonResponse({"options": options, "challenge_id": challenge_id})
    except ValueError as exc:
        return JsonResponse({"error": str(exc)}, status=400)


@require_POST
@ratelimit(key="ip", rate="15/m", method="POST", block=True)
def passkey_login_verify(request):
    try:
        payload = _json_payload(request)
        challenge_id = payload.get("challenge_id")
        credential = payload.get("credential")
        if (
            not isinstance(challenge_id, str)
            or not isinstance(credential, dict)
        ):
            raise ValueError("Érvénytelen jelkulcs-válasz.")
        user = verify_authentication(challenge_id, credential)
    except ValueError as exc:
        return JsonResponse({"error": str(exc)}, status=400)
    next_url = _auth_next_url(request, payload.get("next"))
    if (
        request.user.is_authenticated
        and payload.get("add_account") is True
        and str(request.user.pk) != str(user.pk)
    ):
        clear_auth_continuation(request)
        response = JsonResponse({"redirect": _account_chooser_url(next_url)})
        _remember_device(request, response, user)
        return _add_account_without_switching(request, response, user)

    login(request, user, backend="django.contrib.auth.backends.ModelBackend")
    next_url = _post_login_destination(
        request, user, next_url, count_prompt_login=True
    )
    clear_auth_continuation(request)
    response = JsonResponse({"redirect": next_url})
    # A passkey just worked here, so this device needs no offer.
    _remember_device(request, response, user)
    response = _remember_account(request, response, user)
    return _issue_browser_account_token(request, response, user)


@login_required
@require_POST
@ratelimit(key="user", rate="10/m", method="POST", block=True)
def passkey_registration_options(request):
    return JsonResponse(create_registration_options(request.user))


@login_required
@require_POST
@ratelimit(key="user", rate="10/m", method="POST", block=True)
def passkey_registration_verify(request):
    try:
        payload = _json_payload(request)
        credential = payload.get("credential")
        name = payload.get("name", "Jelkulcs")
        if not isinstance(credential, dict) or not isinstance(name, str):
            raise ValueError("Érvénytelen jelkulcs-válasz.")
        verify_registration(request.user, credential, name)
    except ValueError as exc:
        return JsonResponse({"error": str(exc)}, status=400)

    redirect_to = reverse("security")
    if payload.get("promo") is True:
        promo_next = request.session.pop(PASSKEY_PROMO_SESSION_KEY, None)
        if promo_next:
            redirect_to = _safe_next_url(request, promo_next)
    response = JsonResponse({"redirect": redirect_to})
    _remember_device(request, response, request.user)
    return _remember_account(request, response, request.user)


@login_required
@require_http_methods(["GET", "POST"])
def passkey_promo(request):
    """Offered after a password login; "later" simply continues."""
    next_url = request.session.get(PASSKEY_PROMO_SESSION_KEY)
    kind = _promo_kind(request, request.user)
    if not next_url or not kind:
        request.session.pop(PASSKEY_PROMO_SESSION_KEY, None)
        return redirect(_safe_next_url(request, next_url))
    if request.method == "POST":
        request.session.pop(PASSKEY_PROMO_SESSION_KEY, None)
        response = redirect(_safe_next_url(request, next_url))
        if request.POST.get("device_ready") == "1":
            # "This device already has one": stop asking on this browser.
            _remember_device(request, response, request.user)
        return response
    return render(
        request,
        "auth/passkey_promo.html",
        {"next_url": next_url, "has_passkeys": kind == "device"},
    )


@login_required
@require_POST
def passkey_delete(request, passkey_id: int):
    deleted, _ = Passkey.objects.filter(id=passkey_id, user=request.user).delete()
    if not deleted:
        return JsonResponse({"error": "A jelkulcs nem található."}, status=404)
    return redirect("security")


@require_POST
def logout_view(request):
    user = request.user if request.user.is_authenticated else None
    next_url = request.POST.get("next")
    token_id = request.session.get(BROWSER_ACCOUNT_TOKEN_SESSION_KEY)
    if user and token_id:
        BrowserAccountToken.objects.filter(pk=token_id, user=user).delete()
    logout(request)
    response = redirect(_safe_next_url(request, next_url)) if next_url else redirect("login")
    # Revoke only this browser's current account token. The chooser list and
    # other accounts' tokens deliberately survive logout.
    if user:
        response = _remember_account(request, response, user)
        cookie_name = _account_token_cookie_name(user.pk)
        if cookie_name:
            response.delete_cookie(
                cookie_name,
                path=BROWSER_ACCOUNT_TOKEN_COOKIE_PATH,
                samesite="Lax",
            )
    return response


def csrf_failure(request, reason=""):
    """A readable 403 for failed CSRF checks, with the technical reason for admins."""
    logger.warning("CSRF check failed on %s: %s", request.path, reason)
    return render(request, "csrf_failure.html", {"reason": reason}, status=403)
