"""Forms of the school directory, groups and roles on the dashboard."""

import re

from django import forms
from django.core.exceptions import ValidationError
from django.db.models import Q
from django.utils import timezone
from django.utils.text import slugify

from .directory import group_choices, people_queryset
from .models import (
    CustomUser,
    GroupMailboxAssociation,
    InstitutionalRole,
    ManualGroup,
    RoleAssignment,
    SchoolClass,
)


def unique_slug(queryset, name, *, max_length, fallback):
    base = slugify(name)[:max_length].strip("-") or fallback
    slug, suffix = base, 2
    while queryset.filter(slug=slug).exists():
        tail = f"-{suffix}"
        slug = f"{base[: max_length - len(tail)]}{tail}"
        suffix += 1
    return slug


class PeopleField(forms.CharField):
    """Existing accounts given by e-mail address; the page suggests them by name."""

    def __init__(self, *, queryset, multiple=False, **kwargs):
        self.queryset = queryset
        self.multiple = multiple
        kwargs.setdefault(
            "widget",
            forms.Textarea(attrs={"rows": 3})
            if multiple
            else forms.TextInput(
                attrs={
                    "data-people-search": "",
                    "autocomplete": "off",
                    "placeholder": "Név vagy e-mail-cím",
                }
            ),
        )
        super().__init__(**kwargs)

    def clean(self, value):
        value = super().clean(value)
        emails = list(dict.fromkeys(re.findall(r"[^\s,;<>]+@[^\s,;<>]+", value.lower())))
        if not emails:
            if value:
                raise ValidationError(
                    "Válassz a felajánlott személyek közül, vagy add meg az e-mail-címet."
                )
            return [] if self.multiple else None
        if len(emails) > 1 and not self.multiple:
            raise ValidationError("Egyszerre egy személyt adj meg.")
        people = {person.email: person for person in self.queryset.filter(email__in=emails)}
        if missing := [email for email in emails if email not in people]:
            raise ValidationError(f"Nem választható fiók: {', '.join(missing)}")
        found = [people[email] for email in emails]
        return found if self.multiple else found[0]


def selectable_people(viewer):
    return people_queryset(viewer).filter(is_group_mailbox=False)


class PersonForm(forms.Form):
    def __init__(self, *args, viewer, label="Személy", **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["person"] = PeopleField(
            queryset=selectable_people(viewer), label=label
        )


class PeopleForm(forms.Form):
    def __init__(self, *args, viewer, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["people"] = PeopleField(
            queryset=selectable_people(viewer),
            multiple=True,
            label="E-mail-címek",
            help_text="Szóközzel, vesszővel vagy új sorral elválasztva.",
        )


class ManualGroupForm(forms.ModelForm):
    class Meta:
        model = ManualGroup
        fields = ("name", "description", "parent", "is_public")
        labels = {
            "name": "Csoport neve",
            "description": "Leírás",
            "parent": "Szülőcsoport",
            "is_public": "Közérdekű",
        }
        widgets = {"description": forms.Textarea(attrs={"rows": 3})}
        help_texts = {
            "parent": "A csoport tagjai a szülőcsoport tagjának is számítanak.",
            "is_public": (
                "Megjelenik a csoportok listájában. A nem közérdekű csoport is "
                "megtalálható kereséssel."
            ),
        }

    def __init__(self, *args, user, **kwargs):
        super().__init__(*args, **kwargs)
        parents = ManualGroup.objects.all()
        if not (user.is_staff or user.is_superuser):
            # Members count as members of the parent, so its manager has to agree.
            parents = parents.filter(
                Q(created_by=user) | Q(managers=user) | Q(pk=self.instance.parent_id)
            ).distinct()
            del self.fields["is_public"]
        if self.instance.pk:
            parents = parents.exclude(
                pk__in=self.instance.get_descendants(include_self=True).values("pk")
            )
        self.fields["parent"].queryset = parents
        self.fields["parent"].empty_label = "Nincs"
        self.fields["parent"].label_from_instance = lambda group: group.name

    def save(self, commit=True):
        if not self.instance.slug:
            self.instance.slug = unique_slug(
                ManualGroup.objects.all(),
                self.instance.name,
                max_length=120,
                fallback="csoport",
            )
        return super().save(commit)


class RoleForm(forms.ModelForm):
    class Meta:
        model = InstitutionalRole
        fields = ("name", "description", "is_public", "is_required")
        labels = {
            "name": "Szerepkör neve",
            "description": "Leírás",
            "is_public": "Közérdekű",
            "is_required": "Kötelezően kitöltendő",
        }
        widgets = {"description": forms.Textarea(attrs={"rows": 2})}

    def __init__(self, *args, group, staff, **kwargs):
        super().__init__(*args, **kwargs)
        self.instance.group = group
        if not self.instance.pk:
            self.instance.is_required = False
            self.initial["is_required"] = False
        if not staff:
            del self.fields["is_public"], self.fields["is_required"]

    def save(self, commit=True):
        if not self.instance.slug:
            self.instance.slug = unique_slug(
                InstitutionalRole.objects.filter(group=self.instance.group),
                self.instance.name,
                max_length=80,
                fallback="szerepkor",
            )
        return super().save(commit)


def _date_input():
    # Date inputs only accept ISO values, whatever the active locale is.
    return forms.DateInput(format="%Y-%m-%d", attrs={"type": "date"})


class AssignmentForm(forms.Form):
    starts_on = forms.DateField(label="Kezdete", required=False, widget=_date_input())
    ends_on = forms.DateField(
        label="Utolsó napja",
        required=False,
        widget=_date_input(),
        help_text="Üresen: visszavonásig.",
    )
    field_order = ("person", "starts_on", "ends_on")

    def __init__(self, *args, viewer, role, **kwargs):
        super().__init__(*args, **kwargs)
        self.viewer = viewer
        self.role = role
        self.fields["person"] = PeopleField(
            queryset=selectable_people(viewer), label="Betöltő"
        )
        self.fields["starts_on"].initial = timezone.localdate
        self.order_fields(self.field_order)

    def clean(self):
        data = super().clean()
        if self.errors:
            return data
        self.assignment = RoleAssignment(
            role=self.role,
            user=data["person"],
            starts_on=data["starts_on"],
            ends_on=data["ends_on"],
            assigned_by=self.viewer,
        )
        check_period(self.assignment)
        return data

    def save(self):
        self.assignment.save()
        return self.assignment


class EndAssignmentForm(forms.ModelForm):
    class Meta:
        model = RoleAssignment
        fields = ("ends_on",)
        labels = {"ends_on": "Utolsó napja"}
        widgets = {"ends_on": _date_input()}

    def clean(self):
        data = super().clean()
        if not self.errors:
            self.instance.ends_on = data["ends_on"]
            check_period(self.instance)
        return data


def check_period(assignment):
    if (
        assignment.starts_on
        and assignment.ends_on
        and assignment.ends_on < assignment.starts_on
    ):
        raise ValidationError("Az utolsó nap nem lehet korábbi a kezdetnél.")
    others = RoleAssignment.objects.filter(
        role=assignment.role, user=assignment.user
    ).exclude(pk=assignment.pk)
    if any(assignment.overlaps(other) for other in others):
        raise ValidationError("Ez a személy ebben az időszakban már betölti a szerepkört.")


class SchoolClassForm(forms.ModelForm):
    class Meta:
        model = SchoolClass
        fields = ("homeroom_teacher", "deputy_teacher")

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        teachers = CustomUser.objects.filter(
            is_active=True, is_group_mailbox=False, teacher_profile__isnull=False
        ).order_by("last_name", "first_name", "email")
        for field in self.fields.values():
            field.queryset = teachers
            field.empty_label = "Nincs megadva"
            field.label_from_instance = lambda teacher: (
                f"{teacher.get_full_name() or teacher.email} · {teacher.email}"
            )


class SchoolClassCreateForm(forms.ModelForm):
    class Meta:
        model = SchoolClass
        fields = ("start_year", "section")
        labels = {"start_year": "Kezdés éve", "section": "Szekció"}

    def clean_section(self):
        return self.cleaned_data["section"].strip().upper()


class MailboxMarkForm(forms.Form):
    def __init__(self, *args, viewer, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["person"] = PeopleField(
            queryset=selectable_people(viewer), label="Meglévő fiók"
        )

    def clean_person(self):
        person = self.cleaned_data["person"]
        if person.role_assignments.current().exists():
            raise ValidationError("Ez a fiók szerepkört tölt be, ezért nem lehet postafiók.")
        return person


class MailboxLinkForm(forms.ModelForm):
    group_key = forms.ChoiceField(label="Csoport")

    class Meta:
        model = GroupMailboxAssociation
        fields = ("mailbox", "group_key")
        labels = {"mailbox": "Csoportos postafiók"}

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["mailbox"].queryset = CustomUser.objects.filter(
            is_active=True, is_group_mailbox=True
        ).order_by("email")
        self.fields["mailbox"].label_from_instance = lambda mailbox: mailbox.email
        self.fields["group_key"].choices = [("", "Válassz csoportot"), *group_choices()]
