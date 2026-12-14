from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied
from django.http import HttpResponse
from django.shortcuts import get_object_or_404, render
from django.utils.html import escape
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET

from .models import CustomUser, email_info, year_szekcio_to_str


SCHOOL_NAME = "Kőbányai Szent László Gimnázium"
PUBLIC_SITE_URL = "https://sso.szlg.info"


def _institutional_status(user):
    if not user.is_active:
        return "Inaktív profil"
    if user.is_group_mailbox:
        return "Aktív csoportos postafiók"
    if user.is_student and user.is_teacher:
        return "Aktív diák és pedagógus"
    if user.is_student:
        if user.is_part_time_student:
            return "Aktív esti tagozatos diák"
        return "Aktív diák"
    if user.is_teacher:
        return "Aktív pedagógus"
    if user.is_teacher_or_school_employee:
        return "Aktív iskolai munkatárs"
    return "Aktív SZLG+ profil"


def _signature_institutional_line(user, student_profile):
    parts = []
    is_student = user.is_student or user.is_part_time_student
    if is_student:
        class_name = None
        if (
            student_profile
            and student_profile.kezdes_eve
            and student_profile.szekcio
        ):
            class_name = student_profile.osztaly
        else:
            class_info = email_info(user.email).class_from_email
            if class_info:
                class_name = year_szekcio_to_str(*class_info)

        student_label = "Esti diák" if user.is_part_time_student else "Diák"
        parts.append(
            f"{student_label} · {class_name}" if class_name else student_label
        )

    if user.is_teacher:
        parts.append("Pedagógus")
    elif not is_student and user.is_teacher_or_school_employee:
        parts.append("Iskolai munkatárs")

    return " · ".join(parts)


@login_required
@require_GET
def dashboard_email_signature(request):
    user = request.user
    if not user.has_school_domain_email:
        raise PermissionDenied

    student_profile = getattr(user, "student_profile", None)
    institutional_line = _signature_institutional_line(user, student_profile)

    public_id = str(user.public_id)
    signature_data = {
        "full_name": user.get_full_name() or user.email,
        "email": user.email,
        "phone": user.phone or "",
        "institutional_line": institutional_line,
        "public_id": public_id,
        "school_name": SCHOOL_NAME,
        "site_url": f"{PUBLIC_SITE_URL}/",
        "logo_url": f"{PUBLIC_SITE_URL}/static/img/szlg-bagoly.svg",
        "verify_url": f"{PUBLIC_SITE_URL}/verify/user/{public_id}/",
        "badge_url": f"{PUBLIC_SITE_URL}/badge/user/{public_id}.svg",
    }
    return render(
        request,
        "dashboard_email_signature.html",
        {
            "section": "email-signature",
            "signature_data": signature_data,
            "institutional_line": institutional_line,
            "has_phone": bool((user.phone or "").strip()),
            "manual_groups": user.manual_groups.only("id", "name").order_by(
                "tree_id", "lft"
            ),
            "institutional_roles": (
                user.institutional_roles.only("id", "name").order_by("name")
            ),
        },
    )


@require_GET
@never_cache
def verify_public_user(request, public_id):
    user = get_object_or_404(CustomUser, public_id=public_id)
    public_groups = []
    public_roles = []
    if user.is_active:
        public_groups = list(
            user.manual_groups.filter(is_public=True)
            .only("name")
            .order_by("tree_id", "lft")
        )
        # Institutional roles are already exposed as public directory groups.
        public_roles = list(user.institutional_roles.only("name").order_by("name"))

    return render(
        request,
        "portal/verify_user.html",
        {
            "display_name": user.get_full_name() or "Nincs megadva",
            "institutional_status": _institutional_status(user),
            "public_groups": public_groups,
            "public_roles": public_roles,
            "is_active": user.is_active,
            "school_name": SCHOOL_NAME,
            "verification_message": (
                "Ezt a digitális névjegyet a Kőbányai Szent László Gimnázium "
                "központi SZLG+ rendszere hitelesítette."
            ),
        },
    )


def _verification_badge_svg(is_active):
    if is_active:
        background = "#e8f5ed"
        foreground = "#145c36"
        icon = "#22864a"
        label = "SZLG+ Hitelesített · Aktív tag"
        mark = (
            '<path d="M12.5 17 15.6 20.1 21.5 13.7" fill="none" '
            'stroke="#ffffff" stroke-width="2.2" stroke-linecap="round" '
            'stroke-linejoin="round"/>'
        )
    else:
        background = "#eef0f2"
        foreground = "#48545c"
        icon = "#697680"
        label = "SZLG+ · Inaktív profil"
        mark = (
            '<path d="M16 11.5h2v6h-2zm0 8h2v2h-2z" '
            'fill="#ffffff"/>'
        )

    return (
        '<svg xmlns="http://www.w3.org/2000/svg" width="224" height="34" '
        'viewBox="0 0 224 34" role="img" aria-label="'
        f'{escape(label)}'
        '"><title>'
        f'{escape(label)}'
        '</title>'
        f'<rect x="0.5" y="0.5" width="223" height="33" rx="8" fill="{background}"/>'
        f'<circle cx="17" cy="17" r="10" fill="{icon}"/>'
        f'{mark}'
        f'<text x="34" y="21.5" fill="{foreground}" font-family="Arial, Helvetica, sans-serif" '
        'font-size="12" font-weight="700">'
        f'{escape(label)}'
        '</text></svg>'
    )


@require_GET
@never_cache
def user_verification_badge(request, public_id):
    user = get_object_or_404(
        CustomUser.objects.only("is_active"), public_id=public_id
    )
    response = HttpResponse(
        _verification_badge_svg(user.is_active),
        content_type="image/svg+xml; charset=utf-8",
    )
    response["X-Content-Type-Options"] = "nosniff"
    response["Content-Disposition"] = "inline; filename=szlg-plus-verified.svg"
    return response
