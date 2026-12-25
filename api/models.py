import datetime
import re
import uuid
from contextlib import contextmanager
from contextvars import ContextVar
from urllib.parse import urlencode

from django.contrib.auth.base_user import BaseUserManager
from django.contrib.auth.models import AbstractUser, Group
from django.core.exceptions import ValidationError
from django.core.validators import MaxValueValidator, MinValueValidator
from django.db import models
from django.utils import timezone
from django.utils.text import slugify
from mptt.fields import TreeForeignKey
from mptt.models import MPTTModel
from solo.models import SingletonModel

from .utils import Colors


class BotRegistrationAttempt(models.Model):
    """Stores registration submissions that filled the hidden honeypot field."""

    timestamp = models.DateTimeField(auto_now_add=True)
    form_data = models.JSONField(
        help_text="Submitted form fields (passwords and CSRF tokens excluded)"
    )

    class Meta:
        verbose_name = "Bot Registration Attempt"
        verbose_name_plural = "Bot Registration Attempts"
        ordering = ["-timestamp"]

    def __str__(self):
        return f"Bot attempt at {self.timestamp}"


def year_szekcio_to_str(startYear: int, szekcio: str) -> str:
    current_year = datetime.date.today().year
    current_month = datetime.date.today().month
    school_year = current_year
    if current_month < 9:
        school_year -= 1

    graduation_year = startYear + 4
    if szekcio in ['A', 'E', 'F']:
        graduation_year += 1

    if school_year >= graduation_year:
        return f"{startYear}{szekcio}"
    else:
        years_passed = school_year - startYear
        if szekcio in ['A', 'E', 'F']:
            if years_passed == 0:
                return f"KNY{szekcio}" if szekcio == 'A' else f"NY{szekcio}"
            else:
                # years_passed 1 = 9. F, years_passed 2 = 10. F, etc.
                return f"{8 + years_passed}. {szekcio}"
        else:
            # B, C, D classes: years_passed 0 = 9., years_passed 1 = 10., etc.
            return f"{9 + years_passed}. {szekcio}"

def class_str_to_year_szekcio(class_str: str) -> tuple[int, str]:
    # Smart function that can convert from any typo if there is a valid class: 
    # KNYA, knya, nya, NYA, 0.a, 0.A, 0A, 9.NYA, 9. KNYA -> KNYA
    # 10F, 2023F, 10. F, 10.f -> 10F
    # post-graduate classes, are tricky, drop an error if there are certainly two valid answers (for example 2000A can be a class that either refers to the class starting in 2000 with szekcio A or a class graduated in 2000 with szekcio A)
    class_str = class_str.strip().upper().replace(" ", "")
    if class_str.startswith("KNY"):
        return (0, "A")
    if class_str.startswith("NY"):
        return (0, class_str[-1])
    if "." in class_str:
        parts = class_str.split(".")
        return (int(parts[0]), parts[1])
    if class_str[0].isdigit():
        return (int(class_str[:-1]), class_str[-1])
    if class_str.isdigit():
        return (int(class_str), "")
    # If none of the above conditions are met, we cannot parse the class string.
    raise ValueError(f"Cannot parse class string: {class_str}")

class email_info:
    def __init__(self, email: str, school_domain: str | None = None):
        self.email = email.strip().lower()
        self.school_domain = (
            school_domain if school_domain is not None else get_school_domain()
        )

    @property
    def local_part(self) -> str:
        return self.email.partition("@")[0]

    # E-mail formats:
    # Group: group@szlgbp.hu
    # Teacher/School employee: lastname.firstname@szlgbp.hu
    # Full-time Student: lastname.firstname.23a@szlgbp.hu (23 - start year, a - szekció)
    # Part-time Student: lastname.firstname.23af@szlgbp.hu (23 - start year, a - szekció, f - part-time)
    # Computer test accounts: x.y.12g@szlgbp.hu (if there is any numbering g, it indicates test account)

    @property
    def is_in_school_domain(self) -> bool:
        domain = (self.school_domain or "").strip().lower()
        if not domain:
            return False
        if not domain.startswith("@"):
            domain = "@" + domain.lstrip("@")
        return self.email.endswith(domain)

    @property
    def is_student(self) -> bool:
        match = re.search(r"\.\d{2,4}[a-z](f)?$", self.local_part)
        return self.is_in_school_domain and not self.local_part.startswith("x.") and bool(match and not match.group(1))

    @property
    def is_part_time_student(self) -> bool:
        return (
            self.is_in_school_domain
            and not self.local_part.startswith("x.")
            and bool(re.search(r"\.\d{2,4}[a-z]f$", self.local_part))
        )

    @property
    def class_from_email(self) -> tuple[int, str] | None:
        """Return the student's cohort and section encoded in a school e-mail."""
        if not (self.is_student or self.is_part_time_student):
            return None
        match = re.search(r"\.(\d{2,4})([a-z])f?$", self.local_part)
        if not match:
            return None

        year_text, section = match.groups()
        year = int(year_text)
        current_year = datetime.date.today().year
        if len(year_text) == 2:
            candidates = [century + year for century in (1900, 2000, 2100)]
            plausible = [candidate for candidate in candidates if candidate <= current_year + 5]
            year = min(plausible, key=lambda candidate: abs(candidate - current_year))
        if year < 1900 or year > current_year + 5:
            return None
        return year, section.upper()

    @property
    def is_computer_test_account(self) -> bool:
        return (
            self.is_in_school_domain
            and self.local_part.startswith("x.")
            and any(char.isdigit() for char in self.local_part.split(".")[-1])
        )
    
    @property
    def is_group_email(self) -> bool:
        return (
            self.is_in_school_domain
            and not self.local_part.startswith("x.")
            and "." not in self.local_part
            and not any(char.isdigit() for char in self.local_part)
        )

    @property
    def is_teacher_or_school_employee(self) -> bool:
        return (
            self.is_in_school_domain
            and not self.local_part.startswith("x.")
            and "." in self.local_part
            and not bool(re.search(r"\.\d{2,4}[a-z]f?$", self.local_part))
            and not any(char.isdigit() for char in self.local_part)
        )

    @property
    def what_am_i(self) -> str:

        account_types = [
            (self.is_student, "Nappali tagozatos diák"),
            (self.is_part_time_student, "Esti tagozatos diák"),
            (self.is_computer_test_account, "Számítógéptermi teszt fiók"),
            (self.is_group_email, "Csoportos e-mail"),
            (self.is_teacher_or_school_employee, "Tanár/iskolai alkalmazott"),
        ]

        for attr_value, description in account_types:
            if attr_value   :
                return description
        return "Ismeretlen"


class CustomUserManager(BaseUserManager):
    use_in_migrations = True

    def create_user(self, email: str, password: str | None = None, **extra_fields):
        if not email:
            raise ValueError("An email address is required.")
        user = self.model(email=self.normalize_email(email).lower(), **extra_fields)
        user.set_password(password)
        user.save(using=self._db)
        return user

    def create_superuser(self, email: str, password: str | None = None, **extra_fields):
        extra_fields.setdefault("is_staff", True)
        extra_fields.setdefault("is_superuser", True)
        extra_fields.setdefault("is_active", True)
        if extra_fields.get("is_staff") is not True:
            raise ValueError("A superuser must have is_staff=True.")
        if extra_fields.get("is_superuser") is not True:
            raise ValueError("A superuser must have is_superuser=True.")
        return self.create_user(email, password, **extra_fields)


class AccountReviewStatus(models.TextChoices):
    NOT_REQUIRED = "not_required", "Nincs szükség felülvizsgálatra"
    PENDING = "pending", "Felülvizsgálatra vár"
    APPROVED = "approved", "Jóváhagyva"
    REJECTED = "rejected", "Elutasítva"


class GrantInteractionDefault(models.TextChoices):
    AUTOMATIC = "auto", "Automatikus átirányítás"
    CONFIRM = "confirm", "Megerősítés és fiókváltás"


class CustomUser(AbstractUser):
    username = None
    email = models.EmailField(unique=True)
    phone = models.CharField(max_length=32, blank=True)
    date_of_birth = models.DateField(null=True, blank=True)
    email_verified = models.BooleanField(default=False)
    profile_picture_allowed = models.BooleanField(
        "profilkép használata engedélyezve",
        default=False,
        help_text=(
            "Ha be van kapcsolva, a felhasználó saját profilkép-URL-t állíthat be. "
            "A szuperfelhasználók automatikusan jogosultak erre."
        ),
    )
    profile_picture_url = models.URLField(
        "profilkép URL-je",
        max_length=500,
        blank=True,
        help_text="A felhasználó által megadott kép címe; csak engedélyezett profilképnél használjuk.",
    )
    account_review_status = models.CharField(
        "fiókfelülvizsgálati állapot",
        max_length=20,
        choices=AccountReviewStatus.choices,
        default=AccountReviewStatus.NOT_REQUIRED,
        db_index=True,
    )
    grant_interaction_default = models.CharField(
        "alkalmazás-bejelentkezési alapbeállítás",
        max_length=8,
        choices=GrantInteractionDefault.choices,
        default=GrantInteractionDefault.CONFIRM,
        help_text=(
            "Az alkalmazások alapértelmezett belépési módja. Az Engedélyek oldalon "
            "alkalmazásonként felülírhatod."
        ),
    )
    privacy_consent_at = models.DateTimeField(
        "adatkezelési hozzájárulás időpontja",
        null=True,
        blank=True,
        editable=False,
    )
    import_sources = models.JSONField(
        "adatimport-források",
        default=list,
        blank=True,
        help_text=(
            "Azon alkalmazások neve és stabil azonosítója, amelyekből a fiók adatait "
            "importáltuk. Az importáló felület bővíti, nem cseréli le a listát."
        ),
    )
    is_group_mailbox = models.BooleanField(
        "csoportos postafiók",
        default=False,
        help_text="A címtár külön csoportos postafiókként jeleníti meg; ezt ne az e-mail-címből következtesd.",
    )
    oidc_subject = models.UUIDField(default=uuid.uuid4, unique=True, editable=False)
    public_id = models.UUIDField(default=uuid.uuid4, editable=False, unique=True)
    # Overrides PermissionsMixin.groups only to give it a clear, Hungarian name.
    groups = models.ManyToManyField(
        Group,
        verbose_name="jogosultsági körök",
        blank=True,
        help_text=(
            "A felhasználó jogosultsági körei: ezek határozzák meg, mit tehet az SZLG+ "
            "adminisztrációs felületén. Az alkalmazásoknak nem kerülnek át."
        ),
        related_name="user_set",
        related_query_name="user",
    )
    manual_groups = models.ManyToManyField(
        "api.ManualGroup",
        verbose_name="iskolai csoportok",
        blank=True,
        help_text=(
            "A felhasználó iskolai csoportjai (osztály, szakkör stb.): ezeket az "
            "alkalmazások az ID tokenben megkapják."
        ),
        related_name="members",
    )

    USERNAME_FIELD = "email"
    REQUIRED_FIELDS: list[str] = []

    objects = CustomUserManager()

    @property
    def has_school_domain_email(self) -> bool:
        """Whether this account's email belongs to the configured school domain."""
        return email_info(self.email).is_in_school_domain

    @property
    def is_allowed_to_have_profile_picture(self) -> bool:
        """Whether this user may replace their generated avatar with a URL."""
        return self.is_superuser or self.profile_picture_allowed

    @property
    def generated_profile_picture_url(self) -> str:
        """Build a stable, role-colored Dicebear Shadows avatar URL."""
        is_teacher = self.is_teacher
        is_student = self.is_student
        section = None
        if is_student:
            student_profile = getattr(self, "student_profile", None)
            section = (student_profile.szekcio or "").strip() if student_profile else ""
            if not section:
                class_from_email = email_info(self.email).class_from_email
                section = class_from_email[1] if class_from_email else None

        background_color, ink_color = Colors.get_dicebear_colors(
            class_letter=section,
            is_teacher=is_teacher,
            is_student=is_student,
        )
        query = urlencode(
            {
                "backgroundColor": background_color,
                "inkColor": ink_color,
                "seed": str(self.oidc_subject),
            }
        )
        return f"https://api.dicebear.com/10.x/shadows/svg?{query}"

    @property
    def profile_picture(self) -> str:
        """The custom picture when permitted, otherwise this user's placeholder."""
        custom_url = (self.profile_picture_url or "").strip()
        if self.is_allowed_to_have_profile_picture and custom_url:
            return custom_url
        return self.generated_profile_picture_url

    @property
    def is_student(self) -> bool:
        """Check if the user has a student profile."""
        if self.is_group_mailbox:
            return False
        info = email_info(self.email)
        if not info.is_in_school_domain:
            return False
        if hasattr(self, "student_profile"):
            return True
        if hasattr(self, "teacher_profile"):
            return False
        return info.is_student

    @property
    def is_part_time_student(self) -> bool:
        """Check if the user has a part-time student profile."""
        info = email_info(self.email)
        if self.is_group_mailbox or not info.is_in_school_domain:
            return False
        if hasattr(self, "part_time_student_profile"):
            return True
        if hasattr(self, "teacher_profile") and not hasattr(self, "student_profile"):
            return False
        return info.is_part_time_student

    @property
    def is_computer_test_account(self) -> bool:
        """Check if the user has a computer test account profile."""
        if self.is_group_mailbox:
            return False
        info = email_info(self.email)
        if not info.is_in_school_domain:
            return False
        if hasattr(self, "computer_test_account_profile"):
            return True
        if info.is_computer_test_account:
            return True
        return False

    @property
    def is_group_email(self) -> bool:
        """Check if the user has a group email profile."""
        return self.is_group_mailbox

    @property
    def is_teacher_or_school_employee(self) -> bool:
        """Check if the user has a teacher or school employee profile."""
        if self.is_group_mailbox:
            return False
        info = email_info(self.email)
        if not info.is_in_school_domain:
            return False
        if hasattr(self, "teacher_profile") or hasattr(self, "teacher_or_school_employee_profile"):
            return True
        if info.is_teacher_or_school_employee:
            return True
        return False

    @property
    def account_type(self) -> str:
        if self.is_group_mailbox:
            return "Csoportos e-mail"
        if self.is_student and self.is_teacher:
            return "Diák és tanár"
        if self.is_student:
            return (
                "Esti tagozatos diák"
                if self.is_part_time_student
                else "Nappali tagozatos diák"
            )
        account_types = [
            (self.is_teacher, "Tanár/iskolai alkalmazott"),
            (self.is_computer_test_account, "Számítógéptermi teszt fiók"),
            (self.is_group_email, "Csoportos e-mail"),
        ]
        for attr_value, description in account_types:
            if attr_value:
                return description
        return (
            "Egyéb SZLG-s profil"
            if email_info(self.email).is_in_school_domain
            else "Külsős profil"
        )

    @property
    def is_teacher(self) -> bool:
        return (
            not self.is_group_mailbox
            and email_info(self.email).is_in_school_domain
            and hasattr(self, "teacher_profile")
        )

    @property
    def smart_groups(self) -> dict[str, bool]:
        return {
            "student": self.is_student,
            "teacher": self.is_teacher,
            "staff": self.is_staff,
            "part_time_student": self.is_part_time_student,
            "computer_test_account": self.is_computer_test_account,
            "group_email": self.is_group_email,
            "teacher_or_school_employee": self.is_teacher_or_school_employee,
        }

    def current_roles(self):
        """School and group roles the user holds today."""
        return InstitutionalRole.objects.filter(
            pk__in=self.role_assignments.current().values("role_id")
        ).select_related("group")

    def school_groups(self):
        """Direct memberships plus the groups in which the user holds a role today."""
        return ManualGroup.objects.filter(
            models.Q(pk__in=self.manual_groups.values("pk"))
            | models.Q(pk__in=self.current_roles().values("group_id"))
        )

    def get_full_name(self) -> str:
        return f"{self.last_name} {self.first_name}".strip()

    def save(self, *args, **kwargs):
        self.email = self.email.strip().lower()
        was_active = None
        update_fields = kwargs.get("update_fields")
        active_may_change = (
            update_fields is None
            or "is_active" in update_fields
            or "account_review_status" in update_fields
        )
        if self.pk and active_may_change:
            was_active = type(self).objects.filter(pk=self.pk).values_list(
                "is_active", flat=True
            ).first()

        if self.account_review_status in {
            AccountReviewStatus.PENDING,
            AccountReviewStatus.REJECTED,
        }:
            self.is_active = False
            self.email_verified = False
            update_fields = kwargs.get("update_fields")
            if update_fields is not None:
                kwargs["update_fields"] = set(update_fields) | {
                    "is_active",
                    "email_verified",
                }

        school_domain = (get_school_domain() or "").strip().lower()
        if school_domain and not school_domain.startswith("@"):
            school_domain = "@" + school_domain.lstrip("@")
        if (
            school_domain
            and self.email.endswith(school_domain)
            and self.account_review_status
            not in {AccountReviewStatus.PENDING, AccountReviewStatus.REJECTED}
        ):
            self.email_verified = True

        super().save(*args, **kwargs)
        if was_active is not None and bool(was_active) != bool(self.is_active):
            BrowserAccountToken.objects.filter(user_id=self.pk).delete()

    def __str__(self) -> str:
        return self.email


class ManualReviewRequest(models.Model):
    class ApplicantType(models.TextChoices):
        STUDENT = "student", "Diák"
        TEACHER = "teacher", "Tanár"
        SCHOOL_EMPLOYEE = "school_employee", "Egyéb iskolai munkatárs"

    user = models.OneToOneField(
        CustomUser,
        on_delete=models.CASCADE,
        related_name="manual_review_request",
        verbose_name="felhasználó",
    )
    applicant_type = models.CharField(
        "jelentkező típusa",
        max_length=24,
        choices=ApplicantType.choices,
    )
    position = models.CharField("beosztás / munkakör", max_length=120, blank=True)
    employee_number = models.CharField("munkatársi azonosító", max_length=32, blank=True)
    reviewer_note = models.TextField("adminisztrátori megjegyzés", blank=True)
    submitted_at = models.DateTimeField("jelentkezés ideje", auto_now_add=True)
    reviewed_at = models.DateTimeField("felülvizsgálat ideje", null=True, blank=True)
    reviewed_by = models.ForeignKey(
        CustomUser,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="manual_reviews_performed",
        verbose_name="felülvizsgáló",
    )

    class Meta:
        ordering = ("-submitted_at",)
        verbose_name = "manuális felülvizsgálat"
        verbose_name_plural = "manuális felülvizsgálatok"

    def __str__(self) -> str:
        return f"{self.user.email} · {self.get_applicant_type_display()}"


class SchoolAccountOTP(models.Model):
    user = models.OneToOneField(
        CustomUser,
        on_delete=models.CASCADE,
        primary_key=True,
        related_name="school_account_otp",
    )
    challenge_id = models.UUIDField(default=uuid.uuid4, unique=True, editable=False)
    code_hash = models.CharField(max_length=128)
    expires_at = models.DateTimeField()
    attempts = models.PositiveSmallIntegerField(default=0)
    verified_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name = "iskolai fiók e-mail-kód"
        verbose_name_plural = "iskolai fiók e-mail-kódok"


class StudentProfile(models.Model):
    user = models.OneToOneField(
        CustomUser,
        on_delete=models.CASCADE,
        related_name="student_profile",
    )
    om_id = models.CharField(max_length=32, blank=True, verbose_name="OM azonosító", help_text="A diák OM azonosítója.")

    kezdes_eve = models.PositiveIntegerField(blank=True, null=True, verbose_name="Kezdés éve", help_text="A diák iskolai tanulmányainak kezdési éve.")

    szekcio = models.CharField(max_length=10, blank=True, verbose_name="Szekció", help_text="A diák iskolai szekciója.")

    tagozat = models.ForeignKey(
        "api.Tagozat",
        on_delete=models.SET_NULL,
        blank=True,
        null=True,
        verbose_name="Tagozat",
        help_text="A diák iskolai tagozata.",
    )

    @property
    def osztaly(self) -> str:
        return year_szekcio_to_str(self.kezdes_eve, self.szekcio)

    class Meta:
        verbose_name = "diák profil"
        verbose_name_plural = "diák profilok"
        ordering = ["user__last_name", "user__first_name"]

    def __str__(self) -> str:
        return f"Student: {self.user.get_full_name() if self.user.get_full_name() else self.user.email}"

class Tagozat(models.Model):
    name = models.CharField(max_length=100, verbose_name="Tagozat", help_text="A diák iskolai tagozata.")
    slug = models.SlugField(max_length=120, unique=True)

    class Meta:
        ordering = ["name"]
        verbose_name = "tagozat"
        verbose_name_plural = "tagozatok"

    def save(self, *args, **kwargs):
        if not self.slug:
            self.slug = slugify(self.name)
        super().save(*args, **kwargs)   

    def __str__(self) -> str:
        return self.name

class TeacherProfile(models.Model):
    user = models.OneToOneField(
        CustomUser,
        on_delete=models.CASCADE,
        related_name="teacher_profile",
    )
    employee_number = models.CharField(max_length=32, blank=True)

    def __str__(self) -> str:
        return f"Teacher: {self.user.get_full_name() if self.user.get_full_name() else self.user.email}"


class ManualGroup(MPTTModel):
    name = models.CharField(max_length=100)
    slug = models.SlugField(max_length=120, unique=True)
    description = models.TextField(blank=True)
    is_public = models.BooleanField(
        "közérdekű",
        default=False,
        help_text="A közérdekű csoport megjelenik a böngészhető csoportlistában.",
    )
    created_by = models.ForeignKey(
        "api.CustomUser",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="created_manual_groups",
        verbose_name="létrehozó",
    )
    managers = models.ManyToManyField(
        "api.CustomUser",
        blank=True,
        related_name="managed_manual_groups",
        verbose_name="csoportkezelők",
    )
    parent = TreeForeignKey(
        "self",
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name="children",
    )

    class MPTTMeta:
        order_insertion_by = ["name"]

    class Meta:
        ordering = ["tree_id", "lft"]
        verbose_name = "iskolai csoport"
        verbose_name_plural = "iskolai csoportok"

    def save(self, *args, **kwargs):
        if not self.slug:
            self.slug = slugify(self.name)
        super().save(*args, **kwargs)

    @property
    def full_path(self) -> str:
        return "/".join(
            self.get_ancestors(include_self=True).values_list("slug", flat=True)
        )

    @property
    def directory_key(self) -> str:
        return f"manual-{self.slug}"

    def __str__(self) -> str:
        return self.full_path


class SchoolClass(models.Model):
    """An administrable class record; student membership is derived from profiles."""

    start_year = models.PositiveIntegerField("kezdés éve")
    section = models.CharField("szekció", max_length=10)
    homeroom_teacher = models.ForeignKey(
        "api.CustomUser",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="homeroom_classes",
        verbose_name="osztályfőnök",
    )
    deputy_teacher = models.ForeignKey(
        "api.CustomUser",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="deputy_classes",
        verbose_name="osztályfőnök-helyettes",
    )

    class Meta:
        ordering = ["start_year", "section"]
        constraints = [
            models.UniqueConstraint(
                fields=("start_year", "section"), name="api_unique_school_class"
            )
        ]
        verbose_name = "osztály"
        verbose_name_plural = "osztályok"

    @property
    def name(self) -> str:
        return year_szekcio_to_str(self.start_year, self.section)

    def __str__(self) -> str:
        return self.name

    def save(self, *args, **kwargs):
        self.section = self.section.strip().upper()
        super().save(*args, **kwargs)

    def clean(self):
        self.section = self.section.strip().upper()
        errors = {}
        for field, label in (
            ("homeroom_teacher", "Osztályfőnök"),
            ("deputy_teacher", "Osztályfőnök-helyettes"),
        ):
            user_id = getattr(self, f"{field}_id", None)
            if user_id and not CustomUser.objects.filter(
                pk=user_id,
                is_group_mailbox=False,
                teacher_profile__isnull=False,
            ).exists():
                errors[field] = f"{label} csak tanári profillal rendelkező fiók lehet."
        if errors:
            raise ValidationError(errors)


class InstitutionalRole(models.Model):
    """A role in the school or in one school group, independent of SZLG+ permissions."""

    group = models.ForeignKey(
        ManualGroup,
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name="roles",
        verbose_name="iskolai csoport",
        help_text="Üresen hagyva az egész iskolára vonatkozó szerepkör.",
    )
    slug = models.SlugField("azonosító", max_length=80)
    name = models.CharField("szerepkör neve", max_length=120)
    description = models.TextField("leírás", blank=True)
    is_public = models.BooleanField(
        "közérdekű",
        default=False,
        help_text=(
            "A betöltő neve, szerepköre és iskolai e-mail-címe nyilvános: megjelenik a "
            "digitális névjegyén, és bármelyik csatlakozó alkalmazás lekérheti. "
            "A csoport többi tagjára nem vonatkozik."
        ),
    )
    is_required = models.BooleanField(
        "kötelezően kitöltendő",
        default=True,
        help_text="A hiányzó szerepkör megjelenik az adminisztrátori teendőlistában.",
    )

    class Meta:
        ordering = ["name"]
        constraints = [
            models.UniqueConstraint(
                fields=("slug",),
                condition=models.Q(group__isnull=True),
                name="api_unique_school_role_slug",
                violation_error_message="Már van iskolai szerepkör ezzel az azonosítóval.",
            ),
            models.UniqueConstraint(
                fields=("group", "slug"),
                name="api_unique_group_role_slug",
                violation_error_message=(
                    "Ebben a csoportban már van szerepkör ezzel az azonosítóval."
                ),
            ),
        ]
        verbose_name = "iskolai szerepkör"
        verbose_name_plural = "iskolai szerepkörök"

    def save(self, *args, **kwargs):
        if not self.slug:
            self.slug = slugify(self.name)
        super().save(*args, **kwargs)

    @property
    def display_name(self) -> str:
        return f"{self.group.name} – {self.name}" if self.group_id else self.name

    @property
    def directory_key(self) -> str:
        # Slugs cannot contain a colon, so the two forms never collide.
        if self.group_id:
            return f"szerepkor-{self.group.slug}:{self.slug}"
        return f"szerepkor-{self.slug}"

    def current_holders(self):
        return CustomUser.objects.filter(
            pk__in=self.assignments.current().values("user_id")
        )

    def __str__(self) -> str:
        return self.display_name


class RoleAssignmentQuerySet(models.QuerySet):
    def current(self, on=None):
        """Assignments in force on a day (today by default); both end dates are inclusive."""
        day = on or timezone.localdate()
        return self.filter(
            models.Q(starts_on__isnull=True) | models.Q(starts_on__lte=day),
            models.Q(ends_on__isnull=True) | models.Q(ends_on__gte=day),
        )


class RoleAssignment(models.Model):
    """Who holds a role and when. Ended assignments are kept as history."""

    role = models.ForeignKey(
        InstitutionalRole,
        on_delete=models.CASCADE,
        related_name="assignments",
        verbose_name="szerepkör",
    )
    user = models.ForeignKey(
        "api.CustomUser",
        on_delete=models.CASCADE,
        related_name="role_assignments",
        verbose_name="betöltő",
    )
    starts_on = models.DateField(
        "kezdete", null=True, blank=True, help_text="Üresen: nem ismert vagy azonnal."
    )
    ends_on = models.DateField(
        "utolsó napja", null=True, blank=True, help_text="Üresen: visszavonásig."
    )
    assigned_by = models.ForeignKey(
        "api.CustomUser",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        editable=False,
        related_name="+",
        verbose_name="kijelölte",
    )
    created_at = models.DateTimeField("rögzítve", auto_now_add=True)

    objects = RoleAssignmentQuerySet.as_manager()

    class Meta:
        ordering = ["role", models.F("starts_on").desc(nulls_last=True), "pk"]
        constraints = [
            models.CheckConstraint(
                condition=models.Q(starts_on__isnull=True)
                | models.Q(ends_on__isnull=True)
                | models.Q(ends_on__gte=models.F("starts_on")),
                name="api_role_assignment_dates",
                violation_error_message="Az utolsó nap nem lehet korábbi a kezdetnél.",
            ),
            models.UniqueConstraint(
                fields=("role", "user"),
                condition=models.Q(ends_on__isnull=True),
                name="api_unique_open_role_assignment",
                violation_error_message="Ez a személy már betölti ezt a szerepkört.",
            ),
        ]
        verbose_name = "szerepkör betöltése"
        verbose_name_plural = "szerepkörök betöltése"

    def clean(self):
        if self.user_id and self.user.is_group_mailbox:
            raise ValidationError(
                {"user": "Csoportos postafiók nem tölthet be szerepkört."}
            )

    def overlaps(self, other) -> bool:
        return (
            self.starts_on is None or other.ends_on is None or self.starts_on <= other.ends_on
        ) and (
            other.starts_on is None or self.ends_on is None or other.starts_on <= self.ends_on
        )

    def __str__(self) -> str:
        return f"{self.role} – {self.user}"


class GroupMailboxAssociation(models.Model):
    """Connects an explicitly marked mailbox account to a directory group key."""

    mailbox = models.ForeignKey(
        "api.CustomUser",
        on_delete=models.CASCADE,
        related_name="group_mailbox_associations",
        verbose_name="csoportos postafiók",
    )
    group_key = models.CharField("címtárcsoport", max_length=255)

    class Meta:
        ordering = ["group_key", "mailbox__email"]
        constraints = [
            models.UniqueConstraint(
                fields=("mailbox", "group_key"), name="api_unique_group_mailbox_link"
            )
        ]
        verbose_name = "csoportos postafiók-kapcsolat"
        verbose_name_plural = "csoportos postafiók-kapcsolatok"

    def __str__(self) -> str:
        return f"{self.mailbox.email} → {self.group_key}"

    def clean(self):
        if self.mailbox_id and not self.mailbox.is_group_mailbox:
            raise ValidationError(
                {"mailbox": "Csak csoportos postafiókként megjelölt fiók kapcsolható csoporthoz."}
            )


class PermissionGroup(Group):
    """Django's built-in Group, shown in the admin as an access-rights circle."""

    class Meta:
        proxy = True
        verbose_name = "jogosultsági kör"
        verbose_name_plural = "jogosultsági körök"


class Passkey(models.Model):
    user = models.ForeignKey(
        CustomUser,
        on_delete=models.CASCADE,
        related_name="passkeys",
    )
    credential_id = models.BinaryField(unique=True)
    public_key = models.BinaryField()
    sign_count = models.BigIntegerField(default=0)
    transports = models.CharField(max_length=200, blank=True, default="")
    name = models.CharField("név", max_length=80, blank=True, default="Jelkulcs")
    created_at = models.DateTimeField(auto_now_add=True)
    last_used_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-created_at"]
        verbose_name = "jelkulcs"
        verbose_name_plural = "jelkulcsok"

    def __str__(self) -> str:
        return f"Jelkulcs: {self.name} ({self.user.get_full_name() or self.user.email})"


class WebAuthnChallenge(models.Model):
    key = models.CharField(max_length=64, primary_key=True)
    challenge = models.CharField(max_length=512)
    user = models.ForeignKey(
        CustomUser,
        on_delete=models.CASCADE,
        related_name="webauthn_challenges",
        null=True,
        blank=True,
    )
    account_hint_provided = models.BooleanField(default=False)
    expires_at = models.DateTimeField(db_index=True)

    def __str__(self) -> str:
        return f"WebAuthnChallenge: {self.key} for {self.user.get_full_name() if self.user.get_full_name() else self.user.email}"

class ApplicationProfile(models.Model):
    """Public details about an OAuth application, shown on the consent screen."""

    application = models.OneToOneField(
        "oauth2_provider.Application",
        on_delete=models.CASCADE,
        related_name="profile",
    )
    developer = models.CharField("fejlesztő", max_length=120)
    short_description = models.CharField("rövid leírás", max_length=160)
    required_group_keys = models.JSONField(
        "alkalmazáshoz szükséges csoportok",
        default=list,
        blank=True,
        help_text="Ha meg van adva, legalább egy csoporttagság szükséges az alkalmazás-hozzáféréshez.",
    )
    launch_url = models.URLField(
        "indítási URL",
        blank=True,
        help_text="Az alkalmazás kezdőlapja, ahová a felhasználó az appcsempéről továbblép.",
    )
    privacy_contact_name = models.CharField(
        "adatvédelmi kapcsolattartó",
        max_length=120,
        blank=True,
        help_text="A katalógusban és az engedélyek között megjelenő név vagy szervezet.",
    )
    privacy_contact_email = models.EmailField(
        "adatvédelmi kapcsolattartó e-mail-címe",
        blank=True,
    )
    privacy_policy_url = models.URLField(
        "saját adatkezelési tájékoztató URL-je",
        max_length=500,
        blank=True,
    )
    uses_szlg_privacy_policy = models.BooleanField(
        "az SZLG+ adatkezelési tájékoztatója kiterjed az alkalmazásra",
        default=False,
    )
    terms_of_service_url = models.URLField(
        "saját ÁSZF URL-je",
        max_length=500,
        blank=True,
    )
    uses_szlg_terms_of_service = models.BooleanField(
        "az SZLG+ ÁSZF-je kiterjed az alkalmazásra",
        default=False,
    )
    logo = models.ImageField(
        "logó",
        upload_to="app-logos/",
        blank=True,
        help_text="Négyzet alakú PNG, JPEG vagy WebP kép (SVG nem engedélyezett).",
    )
    verified = models.BooleanField(
        "ellenőrzött",
        default=False,
        help_text="Az iskola által ellenőrzött alkalmazás. Csak adminisztrátor állíthatja.",
    )

    class Meta:
        verbose_name = "alkalmazásprofil"
        verbose_name_plural = "alkalmazásprofilok"

    def save(self, *args, **kwargs):
        previous = None
        if self.pk:
            previous = type(self).objects.filter(pk=self.pk).first()

        verification_fields = (
            "developer",
            "short_description",
            "launch_url",
            "required_group_keys",
            "privacy_contact_name",
            "privacy_contact_email",
            "privacy_policy_url",
            "uses_szlg_privacy_policy",
            "terms_of_service_url",
            "uses_szlg_terms_of_service",
        )
        details_changed = bool(
            previous
            and (
                any(
                    getattr(previous, field) != getattr(self, field)
                    for field in verification_fields
                )
                or previous.logo.name != self.logo.name
            )
        )
        if details_changed:
            self.verified = False
            update_fields = kwargs.get("update_fields")
            if update_fields is not None:
                kwargs["update_fields"] = set(update_fields) | {"verified"}

        super().save(*args, **kwargs)

        if details_changed:
            ApplicationVerificationRequest.objects.filter(
                application_id=self.application_id,
                status__in=("pending", "legacy_review"),
            ).update(
                status="superseded",
                reviewed_at=timezone.now(),
                reviewer_note=(
                    "Az alkalmazás adatai a kérelem beküldése után módosultak. "
                    "A friss adatokkal új ellenőrzési kérelmet kell beküldeni."
                ),
            )

    def __str__(self) -> str:
        return f"{self.application.name} ({self.developer})"


class ApplicationVerificationRequest(models.Model):
    class Status(models.TextChoices):
        PENDING = "pending", "Felülvizsgálatra vár"
        APPROVED = "approved", "Ellenőrzött"
        REJECTED = "rejected", "Elutasítva"
        CHANGES_REQUESTED = "changes_requested", "Javítás szükséges"
        LEGACY_REVIEW = "legacy_review", "Korábbi státusz felülvizsgálata"
        SUPERSEDED = "superseded", "Módosítás miatt új beküldés szükséges"

    application = models.ForeignKey(
        "oauth2_provider.Application",
        on_delete=models.CASCADE,
        related_name="verification_requests",
        verbose_name="alkalmazás",
    )
    submitted_by = models.ForeignKey(
        "api.CustomUser",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="application_verification_requests",
        verbose_name="kérelmező",
    )
    status = models.CharField(
        "állapot",
        max_length=24,
        choices=Status.choices,
        default=Status.PENDING,
        db_index=True,
    )
    developer_note = models.TextField("fejlesztői megjegyzés", blank=True)
    reviewer_note = models.TextField("felülvizsgálói megjegyzés", blank=True)
    submitted_snapshot = models.JSONField(
        "beküldött alkalmazásadatok",
        default=dict,
        blank=True,
        help_text="A kérelem beküldésekor aktuális alkalmazásadatok a változások követéséhez.",
    )
    submitted_at = models.DateTimeField("beküldés ideje", auto_now_add=True)
    reviewed_at = models.DateTimeField("felülvizsgálat ideje", null=True, blank=True)
    reviewed_by = models.ForeignKey(
        "api.CustomUser",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="application_verification_reviews",
        verbose_name="felülvizsgáló",
    )

    class Meta:
        ordering = ("-submitted_at",)
        verbose_name = "alkalmazás-ellenőrzési kérelem"
        verbose_name_plural = "alkalmazás-ellenőrzési kérelmek"
        constraints = [
            models.UniqueConstraint(
                fields=("application",),
                condition=models.Q(
                    status__in=("pending", "legacy_review")
                ),
                name="api_unique_open_application_verification",
            )
        ]

    def __str__(self) -> str:
        return f"{self.application.name} · {self.get_status_display()}"


class UserAppConnection(models.Model):
    """A user's durable consent and sign-in preference for one OAuth app."""

    class InteractionMode(models.TextChoices):
        INHERIT = "inherit", "Felhasználói alapbeállítás követése"
        AUTOMATIC = "auto", "Automatikus átirányítás"
        CONFIRM = "confirm", "Megerősítés és fiókváltás"

    user = models.ForeignKey(
        CustomUser,
        on_delete=models.CASCADE,
        related_name="app_connections",
        verbose_name="felhasználó",
    )
    application = models.ForeignKey(
        "oauth2_provider.Application",
        on_delete=models.CASCADE,
        related_name="user_connections",
        verbose_name="alkalmazás",
    )
    scopes = models.JSONField(
        default=list,
        verbose_name="engedélyezett jogosultságok",
        help_text="Az alkalmazás által korábban jóváhagyott OAuth-jogosultságok.",
    )
    interaction_mode = models.CharField(
        "belépési mód",
        max_length=8,
        choices=InteractionMode.choices,
        default=InteractionMode.INHERIT,
        help_text=(
            "A felhasználói alapbeállítás követése mellett automatikus vagy megerősítéses "
            "módot is választhatsz ehhez az alkalmazáshoz."
        ),
    )
    created_at = models.DateTimeField("első engedélyezés", auto_now_add=True)
    last_used_at = models.DateTimeField("utolsó belépés", null=True, blank=True)

    class Meta:
        verbose_name = "alkalmazáskapcsolat"
        verbose_name_plural = "alkalmazáskapcsolatok"
        constraints = [
            models.UniqueConstraint(
                fields=("user", "application"),
                name="api_unique_user_app_connection",
            )
        ]
        ordering = ("-created_at",)

    def __str__(self) -> str:
        return f"{self.user.email} · {self.application.name}"


class UserPromptState(models.Model):
    """Per-user (and, for passkey offers, per-device) prompt frequency state."""

    class PromptKind(models.TextChoices):
        STUDENT_PROFILE = "student_profile", "Hiányzó diákadatok"
        PASSKEY = "passkey", "Jelkulcs-ajánlat"

    user = models.ForeignKey(
        CustomUser,
        on_delete=models.CASCADE,
        related_name="prompt_states",
        verbose_name="felhasználó",
    )
    prompt_kind = models.CharField("ajánlat típusa", max_length=24, choices=PromptKind.choices)
    device_key = models.CharField(
        "eszközazonosító",
        max_length=64,
        blank=True,
        default="",
        help_text="A jelkulcs-ajánlat gyakoriságánál használt aláírt böngészőazonosító.",
    )
    eligible_login_count = models.PositiveIntegerField(default=0)
    last_prompt_login_count = models.PositiveIntegerField(default=0)
    last_prompted_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        verbose_name = "ajánlat-megjelenítési állapot"
        verbose_name_plural = "ajánlat-megjelenítési állapotok"
        constraints = [
            models.UniqueConstraint(
                fields=("user", "prompt_kind", "device_key"),
                name="api_unique_user_prompt_state",
            )
        ]

    def __str__(self) -> str:
        return f"{self.user.email} · {self.get_prompt_kind_display()}"


class GrantPreferencePromptState(models.Model):
    """Tracks when an automatic-login preference was last declared."""

    user = models.ForeignKey(
        CustomUser,
        on_delete=models.CASCADE,
        related_name="grant_preference_prompt_states",
        verbose_name="felhasználó",
    )
    application = models.ForeignKey(
        "oauth2_provider.Application",
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name="grant_preference_prompt_states",
        verbose_name="alkalmazás",
        help_text="Üresen hagyva a felhasználó összes alkalmazására vonatkozik.",
    )
    authorization_count = models.PositiveIntegerField(default=0)
    last_declared_authorization_count = models.PositiveIntegerField(default=0)
    last_declared_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        verbose_name = "automatikus belépési nyilatkozat állapota"
        verbose_name_plural = "automatikus belépési nyilatkozatok állapotai"
        constraints = [
            models.UniqueConstraint(
                fields=("user", "application"),
                condition=models.Q(application__isnull=False),
                name="api_unique_user_app_grant_prompt_state",
            ),
            models.UniqueConstraint(
                fields=("user",),
                condition=models.Q(application__isnull=True),
                name="api_unique_user_grant_prompt_state",
            ),
        ]


class BrowserAccountToken(models.Model):
    """Hashed, per-browser credential used only to restore an account login."""

    user = models.ForeignKey(
        CustomUser,
        on_delete=models.CASCADE,
        related_name="browser_account_tokens",
        verbose_name="felhasználó",
    )
    token_hash = models.CharField("token hash", max_length=64, unique=True, editable=False)
    session_auth_hash = models.CharField(max_length=128, editable=False)
    expires_at = models.DateTimeField("lejárat", db_index=True)
    created_at = models.DateTimeField("létrehozva", auto_now_add=True)
    last_used_at = models.DateTimeField("utoljára használva", null=True, blank=True)

    class Meta:
        verbose_name = "böngészős fiókváltó token"
        verbose_name_plural = "böngészős fiókváltó tokenek"
        ordering = ("-created_at",)

    def __str__(self) -> str:
        return f"{self.user.email} · {self.expires_at:%Y-%m-%d %H:%M}"


class GlobalConfig(SingletonModel):
    """Site-wide settings. Exactly one row exists; it is created by a migration."""

    class LoginPromptFrequency(models.TextChoices):
        RECOMMENDED = "recommended", "Ajánlott (első alkalom, majd időközönként)"
        NEVER = "never", "Soha"
        EVERY_LOGIN = "every_login", "Minden jogosult bejelentkezésnél"
        EVERY_N_LOGINS = "every_n_logins", "Minden N. jogosult bejelentkezésnél"
        EVERY_N_DAYS = "every_n_days", "N naponta"

    class GrantPreferenceFrequency(models.TextChoices):
        NEVER = "never", "Soha (csak új vagy bővített grantnél)"
        EVERY_N_APP = "every_n_app", "N alkalmazás-bejelentkezésenként / app"
        EVERY_N_USER = "every_n_user", "N alkalmazás-bejelentkezésenként / felhasználó"
        EVERY_N_DAYS = "every_n_days", "N naponta / felhasználó"

    browser_account_token_lifetime_days = models.PositiveSmallIntegerField(
        "böngészős fiókváltó token élettartama (nap)",
        default=7,
        validators=[MinValueValidator(1), MaxValueValidator(30)],
        help_text=(
            "Ennyi ideig lehet ezen a böngészőn jelszó nélkül fiókot váltani. "
            "A lejárat fiókváltáskor sem hosszabbodik meg; utána a felhasználónak "
            "újra hitelesítenie kell magát. A módosítás az új tokenekre érvényes; "
            "a már kiadottak lejárata nem változik. "
            "Biztonsági korlát: 1–30 nap."
        ),
    )
    account_chooser_lifetime_days = models.PositiveSmallIntegerField(
        "fióklista megőrzési ideje (nap)",
        default=90,
        validators=[MinValueValidator(1), MaxValueValidator(365)],
        help_text=(
            "Csak a fiókválasztó listát őrzi meg; önmagában nem engedélyez belépést. "
            "A kijelentkezett fiókok is láthatók maradnak eddig. Érték: 1–365 nap."
        ),
    )
    max_remembered_accounts = models.PositiveSmallIntegerField(
        "megjegyezhető fiókok legnagyobb száma",
        default=5,
        validators=[MinValueValidator(1), MaxValueValidator(10)],
        help_text="A fiókválasztó legfeljebb ennyi legutóbb használt fiókot mutat (1–10).",
    )
    oidc_access_token_lifetime_seconds = models.PositiveIntegerField(
        "OIDC access token élettartama (másodperc)",
        default=3600,
        validators=[MinValueValidator(60), MaxValueValidator(86400)],
        help_text=(
            "Az alkalmazásoknak kiadott hozzáférési token élettartama. "
            "Az új tokenekre érvényes (3600 másodperc = 1 óra); megengedett "
            "tartomány: 60–86 400 másodperc."
        ),
    )
    oidc_id_token_lifetime_seconds = models.PositiveIntegerField(
        "OIDC ID token élettartama (másodperc)",
        default=3600,
        validators=[MinValueValidator(60), MaxValueValidator(86400)],
        help_text=(
            "Az alkalmazásoknak kiadott aláírt ID token élettartama. "
            "Az új tokenekre érvényes (3600 másodperc = 1 óra); megengedett "
            "tartomány: 60–86 400 másodperc."
        ),
    )

    student_profile_prompt_frequency = models.CharField(
        "hiányzó diákadatok bekérésének gyakorisága",
        max_length=20,
        choices=LoginPromptFrequency.choices,
        default=LoginPromptFrequency.RECOMMENDED,
        help_text="A profiloldal csak a még hiányzó mezőket kéri be.",
    )
    student_profile_prompt_every_n_logins = models.PositiveSmallIntegerField(
        "diákadat-bekérés: bejelentkezések száma",
        default=10,
        validators=[MinValueValidator(1)],
        help_text="Az első bekérés után ennyi jogosult belépésenként jelenjen meg újra.",
    )
    student_profile_prompt_interval_days = models.PositiveSmallIntegerField(
        "diákadat-bekérés: napok száma",
        default=30,
        validators=[MinValueValidator(1)],
        help_text="Az ajánlott beállítás ennyi naponta ismétli a bekérést.",
    )
    passkey_prompt_frequency = models.CharField(
        "jelkulcs-ajánlat gyakorisága",
        max_length=20,
        choices=LoginPromptFrequency.choices,
        default=LoginPromptFrequency.RECOMMENDED,
        help_text=(
            "A gyakoriság csak azokra a jelszavas belépésekre vonatkozik, amelyeknél "
            "az adott böngészőn még nincs ismert jelkulcs."
        ),
    )
    passkey_prompt_every_n_logins = models.PositiveSmallIntegerField(
        "jelkulcs-ajánlat: bejelentkezések száma",
        default=10,
        validators=[MinValueValidator(1)],
        help_text="Az első ajánlat után ennyi jogosult jelszavas belépésenként jelenjen meg újra.",
    )
    passkey_prompt_interval_days = models.PositiveSmallIntegerField(
        "jelkulcs-ajánlat: napok száma",
        default=30,
        validators=[MinValueValidator(1)],
        help_text="Az ajánlott beállítás ennyi naponta ismétli az ajánlatot eszközönként.",
    )
    grant_preference_prompt_frequency = models.CharField(
        "automatikus belépési nyilatkozat gyakorisága",
        max_length=20,
        choices=GrantPreferenceFrequency.choices,
        default=GrantPreferenceFrequency.NEVER,
        help_text=(
            "A friss vagy bővített grant képernyőjén mindig megadható a nyilatkozat; "
            "ez a beállítás azt szabályozza, hogy meglévő grantnél mikor kérdezzünk rá újra."
        ),
    )
    grant_preference_prompt_every_n_grants = models.PositiveSmallIntegerField(
        "nyilatkozat: alkalmazás-bejelentkezések száma",
        default=5,
        validators=[MinValueValidator(1)],
        help_text="Ennyi sikeres alkalmazás-bejelentkezés után kérjük újra a nyilatkozatot.",
    )
    grant_preference_prompt_interval_days = models.PositiveSmallIntegerField(
        "nyilatkozat: napok száma",
        default=180,
        validators=[MinValueValidator(1)],
        help_text="Ennyi nap elteltével kérjük újra a nyilatkozatot.",
    )

    school_domain = models.CharField(
        "iskolai domain",
        max_length=255,
        default="@szlgbp.hu",
        help_text="Az iskola által használt e-mail domain.",
        blank=True,
        null=True,
    )

    terms_of_service_url = models.URLField(
        "az SZLG+ ÁSZF URL-je",
        max_length=500,
        blank=True,
        help_text=(
            "A hivatalos, alkalmazásokra is kiterjedő SZLG+ ÁSZF nyilvános URL-je. "
            "Csak akkor engedélyezd az alkalmazásoknál az SZLG+ ÁSZF-re hivatkozást, "
            "ha ez a dokumentum ténylegesen alkalmazható rájuk."
        ),
    )

    administrator_contacts = models.ManyToManyField(
        "api.CustomUser",
        verbose_name="SZLG+ kapcsolattartók",
        blank=True,
        related_name="administrator_contact_for",
        help_text=(
            "Az itt kiválasztott felhasználók elérhetősége megjelenik az adatkezelési "
            "tájékoztatóban és minden olyan felületen, ahol a felhasználót SZLG+ "
            "adminisztrátor megkeresésére kérjük."
        ),
    )

    class Meta:
        verbose_name = "globális beállítások"

    def save(self, *args, **kwargs):
        previous_terms_url = None
        if self.pk:
            previous_terms_url = type(self).objects.filter(pk=self.pk).values_list(
                "terms_of_service_url", flat=True
            ).first()

        super().save(*args, **kwargs)

        update_fields = kwargs.get("update_fields")
        terms_url_was_saved = update_fields is None or "terms_of_service_url" in update_fields
        if (
            previous_terms_url is not None
            and terms_url_was_saved
            and previous_terms_url != self.terms_of_service_url
        ):
            application_ids = ApplicationProfile.objects.filter(
                uses_szlg_terms_of_service=True
            ).values_list("application_id", flat=True)
            ApplicationProfile.objects.filter(
                uses_szlg_terms_of_service=True
            ).update(verified=False)
            ApplicationVerificationRequest.objects.filter(
                application_id__in=application_ids,
                status__in=("pending", "legacy_review"),
            ).update(
                status="superseded",
                reviewed_at=timezone.now(),
                reviewer_note=(
                    "Az alkalmazásokra hivatkozott SZLG+ ÁSZF URL-je megváltozott. "
                    "Az új URL ellenőrzése után új kérelmet kell beküldeni."
                ),
            )

    def delete(self, *args, **kwargs):
        # The single configuration row must always exist.
        return 0, {}

    def __str__(self) -> str:
        return "Globális beállítások"


_school_domain_memo = ContextVar("school_domain_memo", default=None)


@contextmanager
def remember_school_domain():
    """Read the configured school domain once while many accounts are evaluated."""
    token = _school_domain_memo.set(get_school_domain())
    try:
        yield
    finally:
        _school_domain_memo.reset(token)


def get_school_domain() -> str:
    remembered = _school_domain_memo.get()
    if remembered is not None:
        return remembered
    config = GlobalConfig.objects.only("school_domain").first()
    return config.school_domain if config and config.school_domain else "@szlgbp.hu"
