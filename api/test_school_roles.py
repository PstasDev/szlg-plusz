from datetime import timedelta
from types import SimpleNamespace

from django.db import IntegrityError, transaction
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from .directory import directory_groups, get_directory_group, user_school_group_keys
from .models import CustomUser, InstitutionalRole, ManualGroup, RoleAssignment
from .oauth import SZLGPlusOAuth2Validator


class SchoolRoleTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = CustomUser.objects.create_user(
            email="minta.anna@szlgbp.hu",
            password="test-password-123",
            first_name="Anna",
            last_name="Minta",
            email_verified=True,
        )
        cls.studio = ManualGroup.objects.create(name="Stúdió", slug="studio")
        cls.lead = InstitutionalRole.objects.create(
            name="Stúdióvezető", slug="studiovezeto", group=cls.studio
        )
        cls.principal = InstitutionalRole.objects.get(slug="intezmenyvezeto")
        cls.today = timezone.localdate()

    def claims(self):
        return SZLGPlusOAuth2Validator().get_oidc_claims(
            None, None, SimpleNamespace(user=self.user, scopes=["openid", "groups"])
        )

    def test_group_role_makes_its_holder_a_member_of_the_group(self):
        self.lead.assignments.create(user=self.user)

        self.assertEqual(self.claims()["manual_groups"], ["studio"])
        keys = user_school_group_keys(self.user)
        self.assertIn("manual-studio", keys)
        self.assertIn("szerepkor-studio:studiovezeto", keys)
        self.assertEqual(list(get_directory_group("manual-studio").members), [self.user])
        role_group = get_directory_group("szerepkor-studio:studiovezeto")
        self.assertEqual(role_group.name, "Stúdió – Stúdióvezető")
        self.assertEqual(list(role_group.members), [self.user])

    def test_direct_member_with_a_role_is_listed_once(self):
        self.user.manual_groups.add(self.studio)
        self.lead.assignments.create(user=self.user)

        self.assertEqual(get_directory_group("manual-studio").member_count, 1)
        self.assertEqual(list(self.user.school_groups()), [self.studio])

    def test_only_assignments_in_force_count_and_end_dates_are_inclusive(self):
        day = timedelta(days=1)
        for starts_on, ends_on, in_force in (
            (None, None, True),
            (self.today, self.today, True),
            (None, self.today - day, False),
            (self.today + day, None, False),
        ):
            with self.subTest(starts_on=starts_on, ends_on=ends_on):
                assignment = self.lead.assignments.create(
                    user=self.user, starts_on=starts_on, ends_on=ends_on
                )
                self.assertEqual(self.lead.current_holders().exists(), in_force)
                self.assertEqual(self.user.school_groups().exists(), in_force)
                assignment.delete()

    def test_school_role_key_is_unchanged(self):
        self.principal.assignments.create(user=self.user)

        self.assertTrue(self.principal.is_public)
        self.assertIn("szerepkor-intezmenyvezeto", user_school_group_keys(self.user))
        self.assertEqual(self.claims()["manual_groups"], [])

    def test_slugs_are_unique_per_group(self):
        other = ManualGroup.objects.create(name="FTV", slug="ftv")
        InstitutionalRole.objects.create(name="Vezető", slug="studiovezeto", group=other)
        InstitutionalRole.objects.create(name="Vezető", slug="studiovezeto")
        for group in (None, self.studio):
            with self.subTest(group=group), self.assertRaises(IntegrityError):
                with transaction.atomic():
                    InstitutionalRole.objects.create(
                        name="Másik", slug="studiovezeto", group=group
                    )

    def test_roles_of_unlisted_groups_are_hidden_from_browsing(self):
        key = self.lead.directory_key
        browsable = {group.key for group in directory_groups(browsable_only=True)}
        self.assertNotIn(key, browsable)
        self.assertIn("szerepkor-intezmenyvezeto", browsable)
        self.assertIn(key, {group.key for group in directory_groups("studio")})

    def test_profile_lists_current_roles(self):
        self.lead.assignments.create(user=self.user)
        self.client.force_login(self.user)
        self.assertContains(
            self.client.get(reverse("profile")), "Stúdió – Stúdióvezető"
        )


class SchoolRoleAdminTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.admin = CustomUser.objects.create_superuser(
            email="admin@szlgbp.hu", password="test-password-123"
        )
        cls.user = CustomUser.objects.create_user(
            email="minta.anna@szlgbp.hu", password="test-password-123"
        )
        cls.role = InstitutionalRole.objects.get(slug="intezmenyvezeto")

    def save_assignments(self, rows, initial=0):
        self.client.force_login(self.admin)
        data = {
            "name": self.role.name,
            "slug": self.role.slug,
            "assignments-TOTAL_FORMS": len(rows),
            "assignments-INITIAL_FORMS": initial,
        }
        for index, (user, starts_on, ends_on) in enumerate(rows):
            data |= {
                f"assignments-{index}-user": user.pk,
                f"assignments-{index}-starts_on": starts_on,
                f"assignments-{index}-ends_on": ends_on,
            }
        return self.client.post(
            reverse("admin:api_institutionalrole_change", args=[self.role.pk]), data
        )

    def test_admin_records_who_assigned_the_role(self):
        response = self.save_assignments([(self.user, "2026-09-01", "")])

        self.assertEqual(response.status_code, 302)
        assignment = RoleAssignment.objects.get()
        self.assertEqual(assignment.user, self.user)
        self.assertEqual(assignment.assigned_by, self.admin)
        listing = self.client.get(reverse("admin:api_institutionalrole_changelist"))
        self.assertContains(listing, "minta.anna@szlgbp.hu")

    def test_consecutive_periods_are_allowed_but_overlaps_are_not(self):
        rows = [(self.user, "2024-09-01", "2025-08-31"), (self.user, "2025-09-01", "")]
        self.assertEqual(self.save_assignments(rows).status_code, 302)
        RoleAssignment.objects.all().delete()

        rows[1] = (self.user, "2025-08-31", "")
        self.assertContains(self.save_assignments(rows), "átfedő időszakok")
        self.assertFalse(RoleAssignment.objects.exists())

    def test_invalid_dates_and_mailboxes_are_rejected(self):
        self.assertContains(
            self.save_assignments([(self.user, "2026-09-02", "2026-09-01")]),
            "Az utolsó nap nem lehet korábbi a kezdetnél.",
        )
        self.user.is_group_mailbox = True
        self.user.save()
        self.assertContains(
            self.save_assignments([(self.user, "", "")]),
            "Csoportos postafiók nem tölthet be szerepkört.",
        )
        self.assertFalse(RoleAssignment.objects.exists())
