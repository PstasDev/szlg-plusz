from django.contrib import messages
from django.contrib.auth import update_session_auth_hash
from django.contrib.auth.decorators import login_required
from django.contrib.auth.forms import PasswordChangeForm, SetPasswordForm
from django.core.exceptions import PermissionDenied
from django.db import transaction
from django.db.models import Q
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.views.decorators.http import require_GET, require_http_methods, require_POST
from django_ratelimit.decorators import ratelimit
from oauth2_provider.generators import generate_client_secret
from oauth2_provider.models import (
    AccessToken,
    Application,
    Grant,
    IDToken,
    RefreshToken,
)

from api.utils import decide_prefix_a_or_az
from .application_verification import (
    application_verification_checked_at,
    verification_checked_at_subquery,
    verification_missing_requirements,
)
from .forms import ApplicationForm, ProfilePictureForm, UserPreferencesForm
from .grant_preferences import mark_preference_declaration
from .models import (
    ApplicationProfile,
    ApplicationVerificationRequest,
    Passkey,
    UserAppConnection,
    email_info,
)
from .scopes import describe_scopes

MAX_APPLICATIONS_PER_USER = 10


def _own_application(request, pk):
    return get_object_or_404(
        Application.objects.select_related("profile"), pk=pk, user=request.user
    )


@login_required
@require_GET
def dashboard(request):
    user = request.user
    return render(request, "dashboard/profile.html", _profile_context(user))


def _profile_context(
    user, profile_picture_form=None, user_preferences_form=None
):
    student_profile = getattr(user, "student_profile", None)
    teacher_profile = getattr(user, "teacher_profile", None)
    if not email_info(user.email).is_in_school_domain:
        student_profile = None
        teacher_profile = None
    if profile_picture_form is None:
        profile_picture_form = ProfilePictureForm(
            initial={"profile_picture_url": user.profile_picture_url}
        )
    if user_preferences_form is None:
        user_preferences_form = UserPreferencesForm(instance=user)
    return {
        "section": "profile",
        "student_profile": student_profile,
        "teacher_profile": teacher_profile,
        "school_groups": user.school_groups(),
        "school_roles": user.current_roles(),
        "permission_groups": user.groups.all(),
        "has_password": user.has_usable_password(),
        "passkey_count": Passkey.objects.filter(user=user).count(),
        "grant_count": len(_active_grants(user)),
        "application_count": Application.objects.filter(user=user).count(),
        "profile_picture_form": profile_picture_form,
        "user_preferences_form": user_preferences_form,
    }


@login_required
@require_POST
@ratelimit(key="user", rate="10/m", method="POST", block=True)
def profile_picture_update(request):
    user = request.user
    if not user.is_allowed_to_have_profile_picture:
        raise PermissionDenied

    form = ProfilePictureForm(request.POST)
    if form.is_valid():
        user.profile_picture_url = form.cleaned_data["profile_picture_url"]
        user.save(update_fields=["profile_picture_url"])
        messages.success(
            request,
            "A profilképedet frissítettük."
            if user.profile_picture_url
            else "A saját profilképet eltávolítottuk; az automatikus kép jelenik meg.",
        )
        return redirect("profile")

    return render(
        request,
        "dashboard/profile.html",
        _profile_context(user, profile_picture_form=form),
        status=400,
    )


@login_required
@require_POST
@ratelimit(key="user", rate="10/m", method="POST", block=True)
def user_preferences_update(request):
    form = UserPreferencesForm(request.POST, instance=request.user)
    if form.is_valid():
        user = form.save(commit=False)
        user.save(update_fields=["grant_interaction_default"])
        mark_preference_declaration(user)
        messages.success(request, "Az alkalmazás-bejelentkezési beállításaidat mentettük.")
        return redirect("dashboard")

    return render(
        request,
        "dashboard/profile.html",
        _profile_context(request.user, user_preferences_form=form),
        status=400,
    )


@login_required
@require_http_methods(["GET", "POST"])
@ratelimit(key="user", rate="10/m", method="POST", block=True)
def security(request):
    user = request.user
    has_password = user.has_usable_password()
    form_class = PasswordChangeForm if has_password else SetPasswordForm

    if request.method == "POST":
        form = form_class(user, request.POST)
        if form.is_valid():
            form.save()
            update_session_auth_hash(request, form.user)
            messages.success(
                request,
                "A jelszavadat megváltoztattuk." if has_password else "A jelszavadat beállítottuk.",
            )
            return redirect("security")
    else:
        form = form_class(user)

    return render(
        request,
        "dashboard/security.html",
        {
            "section": "security",
            "form": form,
            "has_password": has_password,
            "passkeys": Passkey.objects.filter(user=user),
        },
    )


@login_required
def applications(request):
    return render(
        request,
        "dashboard/applications.html",
        {
            "section": "applications",
            "applications": Application.objects.filter(user=request.user).select_related("profile"),
            "limit_reached": _application_limit_reached(request.user),
        },
    )


def _application_limit_reached(user) -> bool:
    if user.is_staff:
        return False
    return Application.objects.filter(user=user).count() >= MAX_APPLICATIONS_PER_USER


def _render_application(request, application, new_secret=None, status=200):
    try:
        profile = application.profile
    except ApplicationProfile.DoesNotExist:
        profile = None
    verification_request = application.verification_requests.order_by(
        "-submitted_at", "-pk"
    ).first()
    verification_open = bool(
        verification_request
        and verification_request.status
        in (
            ApplicationVerificationRequest.Status.PENDING,
            ApplicationVerificationRequest.Status.LEGACY_REVIEW,
        )
    )
    if profile and profile.verified:
        verification_status = "Ellenőrzött"
        verification_status_kind = "approved"
        application.verification_checked_at = application_verification_checked_at(
            application
        )
    elif verification_request is None:
        verification_status = "Még nem kért ellenőrzés"
        verification_status_kind = "not_requested"
    else:
        verification_statuses = {
            ApplicationVerificationRequest.Status.PENDING: (
                "Felülvizsgálatra vár",
                "pending",
            ),
            ApplicationVerificationRequest.Status.LEGACY_REVIEW: (
                "Korábbi ellenőrzött státusz felülvizsgálatra vár",
                "pending",
            ),
            ApplicationVerificationRequest.Status.CHANGES_REQUESTED: (
                "Javítás szükséges",
                "changes_requested",
            ),
            ApplicationVerificationRequest.Status.REJECTED: (
                "Elutasítva; új kérelem küldhető",
                "rejected",
            ),
            ApplicationVerificationRequest.Status.SUPERSEDED: (
                "Az adatok módosultak; új kérelem szükséges",
                "changes_requested",
            ),
            ApplicationVerificationRequest.Status.APPROVED: (
                "Az ellenőrzés a módosítások miatt már nem érvényes",
                "changes_requested",
            ),
        }
        verification_status, verification_status_kind = verification_statuses[
            verification_request.status
        ]

    return render(
        request,
        "dashboard/application_detail.html",
        {
            "section": "applications",
            "application": application,
            "redirect_uris": application.redirect_uris.split(),
            "new_secret": new_secret,
            "verification_request": verification_request,
            "verification_status": verification_status,
            "verification_status_kind": verification_status_kind,
            "verification_open": verification_open,
            "can_request_verification": bool(
                profile
                and not profile.verified
                and not verification_open
                and not verification_missing_requirements(application)
            ),
            "verification_missing_requirements": (
                verification_missing_requirements(application)
                if profile is not None and not profile.verified
                else []
            ),
        },
        status=status,
    )


@login_required
@require_http_methods(["GET", "POST"])
@ratelimit(key="user", rate="20/h", method="POST", block=True)
def application_new(request):
    if _application_limit_reached(request.user):
        messages.error(
            request,
            f"Legfeljebb {MAX_APPLICATIONS_PER_USER} alkalmazást regisztrálhatsz. "
            "Törölj egyet, mielőtt újat hoznál létre.",
        )
        return redirect("applications")

    if request.method == "POST":
        form = ApplicationForm(request.POST, request.FILES, user=request.user)
        # The model generates the secret on instantiation; it is hashed on save.
        new_secret = form.instance.client_secret
        if form.is_valid():
            with transaction.atomic():
                application = form.save()
            show_secret = new_secret if application.client_type == Application.CLIENT_CONFIDENTIAL else None
            messages.success(request, "Az alkalmazást regisztráltuk.")
            return _render_application(request, application, new_secret=show_secret)
    else:
        form = ApplicationForm(user=request.user)

    return render(
        request,
        "dashboard/application_form.html",
        {"section": "applications", "form": form, "editing": False},
    )


@login_required
def application_detail(request, pk):
    return _render_application(request, _own_application(request, pk))


@login_required
@require_http_methods(["GET", "POST"])
def application_edit(request, pk):
    application = _own_application(request, pk)
    if request.method == "POST":
        form = ApplicationForm(request.POST, request.FILES, instance=application, user=request.user)
        if form.is_valid():
            with transaction.atomic():
                form.save()
            messages.success(request, "Az alkalmazás módosításait elmentettük.")
            return redirect("application-detail", pk=application.pk)
    else:
        form = ApplicationForm(instance=application, user=request.user)

    return render(
        request,
        "dashboard/application_form.html",
        {"section": "applications", "form": form, "editing": True, "application": application},
    )


@login_required
@require_POST
def application_rotate_secret(request, pk):
    application = _own_application(request, pk)
    if application.client_type != Application.CLIENT_CONFIDENTIAL:
        messages.error(request, "Nyilvános alkalmazásnak nincs kliensjelszava.")
        return redirect("application-detail", pk=application.pk)

    new_secret = generate_client_secret()
    application.client_secret = new_secret
    application.save()
    messages.success(
        request,
        "Új kliensjelszót generáltunk. A régi azonnal érvénytelen.",
    )
    return _render_application(request, application, new_secret=new_secret)


@login_required
@require_POST
def application_delete(request, pk):
    application = _own_application(request, pk)
    name = application.name
    with transaction.atomic():
        if hasattr(application, "profile") and application.profile.logo:
            application.profile.logo.delete(save=False)
        application.delete()
    messages.success(request, f"{decide_prefix_a_or_az(name, uppercase=True)} „{name}” alkalmazást töröltük.")
    return redirect("applications")


def _active_grants(user):
    """Durable consents, including expired tokens and legacy token-only grants."""
    now = timezone.now()
    grants = []
    connections = {
        connection.application_id: connection
        for connection in UserAppConnection.objects.filter(user=user).select_related(
            "application", "application__profile"
        )
    }
    token_filter = Q(user=user)
    application_ids = set(connections) | set(
        AccessToken.objects.filter(token_filter, expires__gt=now).values_list(
            "application_id", flat=True
        )
    ) | set(
        RefreshToken.objects.filter(token_filter, revoked__isnull=True).values_list(
            "application_id", flat=True
        )
    )
    for application in (
        Application.objects.filter(pk__in=application_ids)
        .select_related("profile")
        .annotate(verification_checked_at=verification_checked_at_subquery())
    ):
        tokens = AccessToken.objects.filter(user=user, application=application).order_by("-created")
        latest = tokens.first()
        connection = connections.get(application.pk)
        first = tokens.last()
        grants.append(
            {
                "application": application,
                "scopes": describe_scopes(
                    connection.scopes if connection else (latest.scope.split() if latest else [])
                ),
                "authorized_at": (
                    connection.created_at if connection else (first.created if first else None)
                ),
                "last_used": (
                    connection.last_used_at if connection else None
                ) or (latest.created if latest else None),
                "interaction_mode": (
                    connection.interaction_mode
                    if connection
                    else UserAppConnection.InteractionMode.INHERIT
                ),
                "effective_interaction_mode": (
                    connection.interaction_mode
                    if connection
                    and connection.interaction_mode
                    != UserAppConnection.InteractionMode.INHERIT
                    else user.grant_interaction_default
                ),
                "has_connection": connection is not None,
            }
        )
    return sorted(grants, key=lambda grant: grant["last_used"] or now, reverse=True)


@login_required
def grants(request):
    return render(
        request,
        "dashboard/grants.html",
        {"section": "grants", "grants": _active_grants(request.user)},
    )


@login_required
@require_POST
def grant_revoke(request, pk):
    application = get_object_or_404(Application, pk=pk)
    user = request.user
    with transaction.atomic():
        for model in (RefreshToken, AccessToken, IDToken, Grant):
            model.objects.filter(user=user, application=application).delete()
        UserAppConnection.objects.filter(user=user, application=application).delete()
    messages.success(request, f"{decide_prefix_a_or_az(application.name, uppercase=True)} „{application.name}” hozzáférését visszavontuk.")
    return redirect("grants")


@login_required
@require_POST
def grant_interaction_update(request, pk):
    connection = get_object_or_404(
        UserAppConnection.objects.select_related("application"),
        user=request.user,
        application_id=pk,
    )
    mode = request.POST.get("interaction_mode")
    if mode not in UserAppConnection.InteractionMode.values:
        messages.error(request, "Érvénytelen belépési mód.")
    else:
        connection.interaction_mode = mode
        connection.save(update_fields=["interaction_mode"])
        mark_preference_declaration(request.user, connection.application)
        messages.success(
            request,
            f"{decide_prefix_a_or_az(connection.application.name, uppercase=True)} „{connection.application.name}” belépési beállítását frissítettük.",
        )
    return redirect("grants")
