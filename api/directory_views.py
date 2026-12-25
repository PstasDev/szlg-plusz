"""School directory, groups and roles on the dashboard."""

from functools import wraps

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied
from django.core.paginator import Paginator
from django.db import transaction
from django.db.models import Q
from django.http import Http404, HttpResponseBadRequest, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_GET, require_http_methods
from django_ratelimit.decorators import ratelimit

from .access import can_access_school_features
from .directory import (
    directory_groups,
    fold,
    ensure_school_classes,
    get_directory_group,
    gmail_compose_url,
    mailbox_group_links,
    people_queryset,
    school_domain_suffix,
    user_school_group_keys,
    visible_person,
)
from .directory_forms import (
    AssignmentForm,
    EndAssignmentForm,
    MailboxLinkForm,
    MailboxMarkForm,
    ManualGroupForm,
    PeopleForm,
    PersonForm,
    RoleForm,
    SchoolClassCreateForm,
    SchoolClassForm,
)
from .models import (
    CustomUser,
    GroupMailboxAssociation,
    InstitutionalRole,
    ManualGroup,
    RoleAssignment,
    SchoolClass,
    StudentProfile,
    remember_school_domain,
)

MIN_QUERY_LENGTH = 2
MAX_RESULTS = 50
MAX_SUGGESTIONS = 10
MEMBERS_PER_PAGE = 100
MAX_CREATED_GROUPS = 20


def school_login_required(view):
    @wraps(view)
    def wrapper(request, *args, **kwargs):
        if not can_access_school_features(request.user):
            raise PermissionDenied
        return view(request, *args, **kwargs)

    return login_required(wrapper)


def is_directory_staff(user) -> bool:
    return user.is_staff or user.is_superuser


def staff_required(view):
    @wraps(view)
    def wrapper(request, *args, **kwargs):
        if not is_directory_staff(request.user):
            raise PermissionDenied
        return view(request, *args, **kwargs)

    return login_required(wrapper)


def can_manage_group(user, group) -> bool:
    return (
        is_directory_staff(user)
        or group.created_by_id == user.pk
        or group.managers.filter(pk=user.pk).exists()
    )


def _with_profiles(users):
    if isinstance(users, (list, tuple)):
        return users
    return users.select_related("student_profile", "teacher_profile")


def _by_name(users):
    """Sort in Python, because SQLite puts accented initials after Z."""
    return sorted(
        _with_profiles(users),
        key=lambda user: (fold(user.last_name), fold(user.first_name), user.email),
    )


def person_rows(users, viewer):
    """What a viewer may see of people in lists; outside addresses are staff-only."""
    # Pictures depend on the school domain, which would be read again for everyone.
    with remember_school_domain():
        return _person_rows(users, viewer)


def _person_rows(users, viewer):
    suffix = school_domain_suffix()
    staff = is_directory_staff(viewer)
    rows = []
    for user in _with_profiles(users):
        at_school = bool(suffix) and user.email.endswith(suffix)
        student = getattr(user, "student_profile", None)
        detail = ""
        if at_school and student and student.kezdes_eve and student.szekcio:
            detail = student.osztaly
        elif at_school and getattr(user, "teacher_profile", None):
            detail = "Tanár"
        rows.append(
            {
                "pk": user.pk,
                "name": user.get_full_name()
                or (user.email if staff or at_school else "Külsős fiók"),
                "email": user.email if staff or at_school else "",
                "detail": detail,
                "picture": user.profile_picture,
                "url": (
                    reverse("directory-person", args=[user.pk])
                    if user.is_active and (staff or at_school)
                    else ""
                ),
            }
        )
    return rows


def _visible_roles(roles, viewer):
    """Roles of unlisted groups are shown only to the group's own people and staff."""
    if is_directory_staff(viewer):
        return roles
    return roles.filter(
        Q(group__isnull=True)
        | Q(group__is_public=True)
        | Q(group__in=viewer.school_groups())
        | Q(group__managers=viewer)
        | Q(group__created_by=viewer)
    ).distinct()


@school_login_required
@require_GET
def directory(request):
    query = request.GET.get("q", "").strip()
    searched = len(query) >= MIN_QUERY_LENGTH
    context = {"section": "directory", "query": query, "searched": searched}
    if searched:
        found = _by_name(people_queryset(request.user, query))
        shown = found[:MAX_RESULTS]
        context |= {
            "people": person_rows(
                [user for user in shown if not user.is_group_mailbox], request.user
            ),
            "mailboxes": [user for user in shown if user.is_group_mailbox],
            "truncated": len(found) > MAX_RESULTS,
            "max_results": MAX_RESULTS,
        }
    else:
        context["public_roles"] = [
            {"role": role, "holders": person_rows(_holders(role), request.user)}
            for role in InstitutionalRole.objects.filter(
                is_public=True, group__isnull=True
            )
        ]
    return render(request, "dashboard/directory.html", context)


def _holders(role):
    return _by_name(role.current_holders().filter(is_active=True))


@school_login_required
@require_GET
@ratelimit(key="user", rate="120/m", block=True)
def people_suggestions(request):
    query = request.GET.get("q", "").strip()
    people = []
    if len(query) >= MIN_QUERY_LENGTH:
        found = people_queryset(request.user, query).filter(is_group_mailbox=False)
        people = [
            {key: row[key] for key in ("email", "name", "detail", "picture")}
            for row in person_rows(_by_name(found)[:MAX_SUGGESTIONS], request.user)
        ]
    response = JsonResponse({"people": people})
    response["Cache-Control"] = "no-store"
    return response


@school_login_required
@require_GET
def directory_person(request, pk):
    person = visible_person(request.user, pk)
    if person is None:
        raise Http404
    person_keys = set(user_school_group_keys(person))
    visible_keys = set(user_school_group_keys(request.user))
    visible_keys.update(
        group.directory_key
        for group in ManualGroup.objects.filter(
            Q(managers=request.user) | Q(created_by=request.user)
        )
    )
    staff = is_directory_staff(request.user)
    groups = [
        group
        for group in directory_groups()
        if group.key in person_keys
        and group.role is None
        and (staff or group.is_public or group.key in visible_keys)
    ]
    return render(
        request,
        "dashboard/person_detail.html",
        {
            "section": "directory",
            "person": person,
            "row": person_rows([person], request.user)[0],
            "roles": _visible_roles(person.current_roles(), request.user),
            "groups": groups,
            "mailbox_groups": (
                [group for group in mailbox_group_links(person) if staff or group.is_public]
                if person.is_group_mailbox
                else []
            ),
        },
    )


def _class_order(school_class):
    """Preparatory classes, then 9. to 12., then graduates from the latest year."""
    grade, dot, _ = school_class.name.partition(".")
    if dot:
        return (1, int(grade), school_class.section)
    if grade[0].isdigit():
        return (2, -school_class.start_year, school_class.section)
    return (0, 0, school_class.section)


GROUP_SECTIONS = (
    ("Közösségek", ("Kézi csoport",)),
    ("Iskolai szerepkörök", ("Iskolai szerepkör",)),
    ("Osztályok", ("Osztály · diákok",)),
    ("Tagozatok és szekciók", ("Tagozat", "Szekció")),
    ("Automatikus csoportok", ("Automatikus szerepcsoport",)),
)


@school_login_required
@require_GET
def groups(request):
    query = request.GET.get("q", "").strip()
    context = {"section": "groups", "query": query}
    if query:
        context["results"] = directory_groups(query)
    else:
        listed = directory_groups(browsable_only=True)
        listed.sort(
            key=lambda group: _class_order(group.school_class)
            if group.school_class
            else (0, 0, "")
        )
        context["group_sections"] = [
            (title, found)
            for title, labels in GROUP_SECTIONS
            if (found := [group for group in listed if group.type_label in labels])
        ]
        own = ManualGroup.objects.filter(
            Q(pk__in=request.user.school_groups())
            | Q(managers=request.user)
            | Q(created_by=request.user)
        ).distinct()
        managed = set(
            ManualGroup.objects.filter(
                Q(managers=request.user) | Q(created_by=request.user)
            ).values_list("pk", flat=True)
        )
        context["own_groups"] = [(group, group.pk in managed) for group in own]
    return render(request, "dashboard/groups.html", context)


@school_login_required
@require_http_methods(["GET", "POST"])
@ratelimit(key="user", rate="30/h", method="POST", block=True)
def group_new(request):
    limit_reached = (
        not is_directory_staff(request.user)
        and request.user.created_manual_groups.count() >= MAX_CREATED_GROUPS
    )
    form = ManualGroupForm(request.POST or None, user=request.user)
    if request.method == "POST":
        if limit_reached:
            raise PermissionDenied
        if form.is_valid():
            form.instance.created_by = request.user
            group = form.save()
            group.managers.add(request.user)
            messages.success(request, "A csoport elkészült. Most add hozzá a tagokat.")
            return redirect("group-manage", group_key=group.directory_key)
    return render(
        request,
        "dashboard/group_new.html",
        {"section": "groups", "form": form, "limit_reached": limit_reached},
    )


@school_login_required
@require_GET
def group_detail(request, group_key):
    ensure_school_classes()
    group = get_directory_group(group_key)
    if group is None:
        raise Http404
    manual = group.manual_group
    leaders = []
    children = []
    if manual:
        leaders = [
            {"title": role.name, "description": role.description, "holders": holders}
            for role in manual.roles.all()
            if (holders := person_rows(_holders(role), request.user))
        ]
        children = manual.get_children()
        if not is_directory_staff(request.user):
            children = children.filter(
                Q(is_public=True)
                | Q(pk__in=request.user.school_groups())
                | Q(managers=request.user)
                | Q(created_by=request.user)
            ).distinct()
    elif group.school_class:
        leaders = [
            {"title": title, "holders": person_rows([teacher], request.user)}
            for title, teacher in (
                ("Osztályfőnök", group.school_class.homeroom_teacher),
                ("Osztályfőnök-helyettes", group.school_class.deputy_teacher),
            )
            if teacher
        ]
    members = _by_name(group.members)
    page = Paginator(members, MEMBERS_PER_PAGE).get_page(request.GET.get("page"))
    emails = [row["email"] for row in person_rows(members, request.user) if row["email"]]
    return render(
        request,
        "dashboard/group_detail.html",
        {
            "section": "groups",
            "group": group,
            "leaders": leaders,
            "children": children,
            "managers": person_rows(group.managers, request.user) if manual else [],
            "mailboxes": group.mailboxes,
            "page": page,
            "members": person_rows(page.object_list, request.user),
            "can_manage": bool(manual) and can_manage_group(request.user, manual),
            "can_manage_class": bool(group.school_class)
            and is_directory_staff(request.user),
            "gmail_url": gmail_compose_url(emails),
            "recipients": ", ".join(emails),
        },
    )


def _role_rows(roles, viewer):
    """Roles with their holders and forms for the shared role editor."""
    today = timezone.localdate()
    staff = is_directory_staff(viewer)
    rows = []
    for role in roles.prefetch_related("assignments__user"):
        assignments = list(role.assignments.all())
        people = {
            row["pk"]: row
            for row in person_rows([assignment.user for assignment in assignments], viewer)
        }
        active, past = [], []
        for assignment in assignments:
            ended = assignment.ends_on is not None and assignment.ends_on < today
            item = {
                "assignment": assignment,
                "person": people[assignment.user_id],
                "upcoming": assignment.starts_on is not None
                and assignment.starts_on > today,
                "removable": _is_removable(assignment),
                "form": None
                if ended
                else EndAssignmentForm(
                    instance=assignment,
                    initial={"ends_on": assignment.ends_on or today},
                    prefix=f"end-{assignment.pk}",
                ),
            }
            (past if ended else active).append(item)
        rows.append(
            {
                "role": role,
                "active": active,
                "past": past,
                "vacant": not any(not item["upcoming"] for item in active),
                "editable": staff or not role.is_public,
                "form": RoleForm(
                    instance=role, group=role.group, staff=staff, prefix=f"role-{role.pk}"
                ),
                "assign_form": AssignmentForm(
                    viewer=viewer, role=role, prefix=f"assign-{role.pk}"
                ),
            }
        )
    return rows


def _is_removable(assignment) -> bool:
    """Same-day mistakes and future periods can be erased; the rest is history."""
    today = timezone.localdate()
    return timezone.localdate(assignment.created_at) == today or (
        assignment.starts_on is not None and assignment.starts_on > today
    )


def _form_errors(form) -> str:
    return " ".join(
        str(error) if name == "__all__" else f"{form.fields[name].label}: {error}"
        for name, errors in form.errors.items()
        for error in errors
    )


def _save_or_report(request, form, message) -> bool:
    if form.is_valid():
        form.save()
        messages.success(request, message)
        return True
    messages.error(request, _form_errors(form))
    return False


def _get_from_post(request, queryset, field):
    value = request.POST.get(field, "")
    if not value.isdecimal():
        raise Http404
    return get_object_or_404(queryset, pk=value)


def _handle_role_action(request, action, group) -> bool:
    """Role actions of one group, or of the whole school when group is None."""
    roles = InstitutionalRole.objects.filter(group=group)
    staff = is_directory_staff(request.user)
    if action == "create-role":
        form = RoleForm(request.POST, group=group, staff=staff, prefix="new-role")
        _save_or_report(request, form, "A szerepkör elkészült.")
        return True
    if action in {"edit-role", "delete-role", "assign-role"}:
        role = _get_from_post(request, roles, "role")
        if action == "assign-role":
            form = AssignmentForm(
                request.POST, viewer=request.user, role=role, prefix=f"assign-{role.pk}"
            )
            _save_or_report(request, form, f"{role.name}: a betöltőt rögzítettük.")
            return True
        # Public roles are visible to every application, so only staff may change them.
        if role.is_public and not staff:
            raise PermissionDenied
        if action == "edit-role":
            form = RoleForm(
                request.POST,
                instance=role,
                group=group,
                staff=staff,
                prefix=f"role-{role.pk}",
            )
            _save_or_report(request, form, "A szerepkört elmentettük.")
        elif role.assignments.exists():
            messages.error(request, "Olyan szerepkör nem törölhető, amelynek van vagy volt betöltője.")
        else:
            role.delete()
            messages.success(request, "A szerepkört töröltük.")
        return True
    if action in {"end-assignment", "delete-assignment"}:
        assignment = _get_from_post(
            request, RoleAssignment.objects.filter(role__in=roles), "assignment"
        )
        if action == "end-assignment":
            form = EndAssignmentForm(
                request.POST, instance=assignment, prefix=f"end-{assignment.pk}"
            )
            _save_or_report(request, form, "A betöltés utolsó napját rögzítettük.")
        elif _is_removable(assignment):
            assignment.delete()
            messages.success(request, "A betöltést töröltük.")
        else:
            messages.error(request, "Korábbi betöltés nem törölhető; add meg az utolsó napját.")
        return True
    return False


def _handle_people_action(request, action, group) -> bool:
    if action in {"add-member", "add-manager"}:
        form = PersonForm(request.POST, viewer=request.user)
        if form.is_valid():
            person = form.cleaned_data["person"]
            relation = group.members if action == "add-member" else group.managers
            relation.add(person)
            role = "tag" if action == "add-member" else "kezelő"
            messages.success(
                request, f"{person.get_full_name() or person.email} mostantól {role}."
            )
        else:
            messages.error(request, _form_errors(form))
        return True
    if action == "add-members":
        form = PeopleForm(request.POST, viewer=request.user)
        if form.is_valid():
            people = form.cleaned_data["people"]
            group.members.add(*people)
            messages.success(request, f"{len(people)} személyt hozzáadtunk a tagokhoz.")
        else:
            messages.error(request, _form_errors(form))
        return True
    if action in {"remove-member", "remove-manager"}:
        relation = group.members if action == "remove-member" else group.managers
        person = _get_from_post(request, relation.all(), "person")
        relation.remove(person)
        messages.success(request, f"{person.get_full_name() or 'A személy'} eltávolítva.")
        return True
    return False


ACTION_ANCHORS = {
    "add-member": "tagok",
    "add-members": "tagok",
    "remove-member": "tagok",
    "add-manager": "kezelok",
    "remove-manager": "kezelok",
    "create-class": "osztalyok",
    "mark-mailbox": "postafiokok",
    "unmark-mailbox": "postafiokok",
    "link-mailbox": "postafiokok",
    "unlink-mailbox": "postafiokok",
}


def _back_to(url, action):
    return redirect(f"{url}#{ACTION_ANCHORS.get(action, 'szerepkorok')}")


@school_login_required
@require_http_methods(["GET", "POST"])
@ratelimit(key="user", rate="300/h", method="POST", block=True)
def group_manage(request, group_key):
    if not group_key.startswith("manual-"):
        raise Http404
    group = get_object_or_404(ManualGroup, slug=group_key.removeprefix("manual-"))
    if not can_manage_group(request.user, group):
        raise PermissionDenied
    url = reverse("group-manage", args=[group.directory_key])
    details_form = ManualGroupForm(instance=group, user=request.user)
    if request.method == "POST":
        action = request.POST.get("action", "")
        if action == "details":
            details_form = ManualGroupForm(
                request.POST, instance=group, user=request.user
            )
            if details_form.is_valid():
                details_form.save()
                messages.success(request, "A csoport adatait elmentettük.")
                return redirect(url)
            group = ManualGroup.objects.get(pk=group.pk)
        else:
            with transaction.atomic():
                handled = _handle_people_action(
                    request, action, group
                ) or _handle_role_action(request, action, group)
            if not handled:
                return HttpResponseBadRequest("Ismeretlen művelet.")
            if not can_manage_group(request.user, group):
                return redirect("group-detail", group_key=group.directory_key)
            return _back_to(url, action)

    member_page = Paginator(_by_name(group.members.all()), MEMBERS_PER_PAGE).get_page(
        request.GET.get("page")
    )
    return render(
        request,
        "dashboard/group_manage.html",
        {
            "section": "groups",
            "group": group,
            "details_form": details_form,
            "person_form": PersonForm(viewer=request.user, label="Új tag", auto_id="member_%s"),
            "people_form": PeopleForm(viewer=request.user),
            "manager_form": PersonForm(
                viewer=request.user, label="Új kezelő", auto_id="manager_%s"
            ),
            "page": member_page,
            "members": person_rows(member_page.object_list, request.user),
            "managers": person_rows(_by_name(group.managers.all()), request.user),
            "creator": group.created_by,
            "role_rows": _role_rows(group.roles.select_related("group"), request.user),
            "new_role_form": RoleForm(
                group=group, staff=is_directory_staff(request.user), prefix="new-role"
            ),
        },
    )


def _handle_mailbox_action(request, action) -> bool:
    if action == "mark-mailbox":
        form = MailboxMarkForm(request.POST, viewer=request.user)
        if form.is_valid():
            mailbox = form.cleaned_data["person"]
            CustomUser.objects.filter(pk=mailbox.pk).update(is_group_mailbox=True)
            messages.success(request, f"{mailbox.email}: csoportos postafiók.")
        else:
            messages.error(request, _form_errors(form))
        return True
    if action == "unmark-mailbox":
        mailbox = _get_from_post(
            request, CustomUser.objects.filter(is_group_mailbox=True), "mailbox"
        )
        if mailbox.group_mailbox_associations.exists():
            messages.error(request, "Előbb szüntesd meg a postafiók csoportkapcsolatait.")
        else:
            CustomUser.objects.filter(pk=mailbox.pk).update(is_group_mailbox=False)
            messages.success(request, f"{mailbox.email}: újra személyes fiók.")
        return True
    if action == "link-mailbox":
        _save_or_report(
            request, MailboxLinkForm(request.POST), "A postafiókot a csoporthoz kapcsoltuk."
        )
        return True
    if action == "unlink-mailbox":
        _get_from_post(request, GroupMailboxAssociation.objects.all(), "link").delete()
        messages.success(request, "A kapcsolatot megszüntettük.")
        return True
    return False


@staff_required
@require_http_methods(["GET", "POST"])
def directory_manage(request):
    if request.method == "POST":
        action = request.POST.get("action", "")
        with transaction.atomic():
            if action == "create-class":
                _save_or_report(
                    request, SchoolClassCreateForm(request.POST), "Az osztályt rögzítettük."
                )
            elif not (
                _handle_mailbox_action(request, action)
                or _handle_role_action(request, action, None)
            ):
                return HttpResponseBadRequest("Ismeretlen művelet.")
        return _back_to(reverse("directory-manage"), action)

    ensure_school_classes()
    school_roles = InstitutionalRole.objects.filter(group__isnull=True)
    role_rows = _role_rows(school_roles, request.user)
    active_classes = {
        (year, section.strip().upper())
        for year, section in StudentProfile.objects.filter(
            kezdes_eve__isnull=False, user__is_active=True
        ).values_list("kezdes_eve", "szekcio")
    }
    classes = [
        {
            "school_class": school_class,
            "missing": (school_class.start_year, school_class.section) in active_classes
            and not (school_class.homeroom_teacher_id and school_class.deputy_teacher_id),
        }
        for school_class in SchoolClass.objects.select_related(
            "homeroom_teacher", "deputy_teacher"
        )
    ]
    names = {group.key: group.name for group in directory_groups()}
    mailboxes = [
        {
            "mailbox": mailbox,
            "links": [
                {"link": link, "name": names.get(link.group_key)}
                for link in mailbox.group_mailbox_associations.all()
            ],
        }
        for mailbox in CustomUser.objects.filter(is_active=True, is_group_mailbox=True)
        .order_by("email")
        .prefetch_related("group_mailbox_associations")
    ]
    missing_roles = list(
        InstitutionalRole.objects.filter(is_required=True)
        .exclude(pk__in=RoleAssignment.objects.current().values("role_id"))
        .select_related("group")
    )
    return render(
        request,
        "dashboard/directory_manage.html",
        {
            "section": "directory-manage",
            "role_rows": role_rows,
            "new_role_form": RoleForm(group=None, staff=True, prefix="new-role"),
            "classes": classes,
            "class_form": SchoolClassCreateForm(),
            "mailboxes": mailboxes,
            "mailbox_mark_form": MailboxMarkForm(viewer=request.user, auto_id="mark_%s"),
            "mailbox_link_form": MailboxLinkForm(auto_id="link_%s"),
            "missing_roles": missing_roles,
            "missing_class_count": sum(item["missing"] for item in classes),
            "unlinked_mailbox_count": sum(not item["links"] for item in mailboxes),
        },
    )


@staff_required
@require_http_methods(["GET", "POST"])
def class_manage(request, pk):
    school_class = get_object_or_404(SchoolClass, pk=pk)
    form = SchoolClassForm(request.POST or None, instance=school_class)
    if request.method == "POST" and form.is_valid():
        form.save()
        messages.success(request, f"{school_class.name}: a tanárokat elmentettük.")
        return _back_to(reverse("directory-manage"), "create-class")
    return render(
        request,
        "dashboard/class_manage.html",
        {"section": "directory-manage", "school_class": school_class, "form": form},
    )
