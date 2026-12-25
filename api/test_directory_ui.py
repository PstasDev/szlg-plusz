from datetime import timedelta

from django.core.cache import cache
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from .models import (
    CustomUser,
    GroupMailboxAssociation,
    InstitutionalRole,
    ManualGroup,
    RoleAssignment,
    SchoolClass,
    StudentProfile,
    TeacherProfile,
)


class DirectoryUITestCase(TestCase):
    @classmethod
    def setUpTestData(cls):
        def user(email, last_name, first_name, **extra):
            return CustomUser.objects.create_user(
                email=email,
                password="test-password-123",
                last_name=last_name,
                first_name=first_name,
                **extra,
            )

        cls.manager = user("vezeto.vera@szlgbp.hu", "Vezető", "Vera")
        cls.student = user("minta.eva.23f@szlgbp.hu", "Minta", "Éva")
        cls.other = user("masik.mate.23f@szlgbp.hu", "Másik", "Máté")
        cls.staff = user("stab.sara@szlgbp.hu", "Stáb", "Sára", is_staff=True)
        cls.outsider = user("kulsos@example.org", "Külsős", "Kata")
        StudentProfile.objects.create(user=cls.student, kezdes_eve=2023, szekcio="F")
        cls.group = ManualGroup.objects.create(
            name="Stúdió", slug="studio", created_by=cls.manager
        )
        cls.group.members.add(cls.student, cls.outsider)
        cls.role = InstitutionalRole.objects.create(
            name="Stúdióvezető", slug="studiovezeto", group=cls.group, is_required=False
        )
        cls.principal = InstitutionalRole.objects.get(slug="intezmenyvezeto")
        cls.manage_url = reverse("group-manage", args=["manual-studio"])
        cls.staff_url = reverse("directory-manage")

    def setUp(self):
        cache.clear()

    def get(self, user, name, *args, **query):
        self.client.force_login(user)
        return self.client.get(reverse(name, args=args), query)

    def act(self, user, action, url=None, **data):
        self.client.force_login(user)
        return self.client.post(
            url or self.manage_url, {"action": action, **data}, follow=True
        )

    def assign(self, user, role, person, url=None, starts_on="", ends_on=""):
        return self.act(
            user,
            "assign-role",
            url,
            role=role.pk,
            **{
                f"assign-{role.pk}-person": person.email,
                f"assign-{role.pk}-starts_on": starts_on,
                f"assign-{role.pk}-ends_on": ends_on,
            },
        )


class DirectoryAccessTests(DirectoryUITestCase):
    def test_pages_need_a_school_account(self):
        pages = (
            ("directory",),
            ("people-suggestions",),
            ("directory-person", self.student.pk),
            ("groups",),
            ("group-new",),
            ("group-detail", "manual-studio"),
            ("group-manage", "manual-studio"),
            ("directory-manage",),
        )
        for name, *args in pages:
            with self.subTest(name):
                self.client.logout()
                response = self.client.get(reverse(name, args=args))
                self.assertEqual(response.status_code, 302)
                self.assertEqual(self.get(self.outsider, name, *args).status_code, 403)
        self.assertNotContains(
            self.get(self.outsider, "dashboard"), reverse("directory")
        )

    def test_management_is_limited_to_managers_and_staff(self):
        for user, status in (
            (self.manager, 200),
            (self.staff, 200),
            (self.student, 403),
        ):
            with self.subTest(user=user.email):
                self.assertEqual(
                    self.get(user, "group-manage", "manual-studio").status_code, status
                )
        self.assertEqual(self.act(self.student, "add-member").status_code, 403)
        for user, status in ((self.manager, 403), (self.staff, 200)):
            with self.subTest(user=user.email):
                self.assertEqual(self.get(user, "directory-manage").status_code, status)
        response = self.act(self.manager, "create-role", self.staff_url)
        self.assertEqual(response.status_code, 403)


class DirectorySearchTests(DirectoryUITestCase):
    def test_search_ignores_accents_and_case(self):
        for query in ("eva", "ÉVA", "minta éva", "éva minta", "minta.eva"):
            with self.subTest(query=query):
                response = self.get(self.other, "directory", q=query)
                self.assertContains(response, "Minta Éva")
                self.assertNotContains(response, "Vezető Vera")

    def test_outside_accounts_are_visible_only_to_staff(self):
        self.assertNotContains(
            self.get(self.other, "directory", q="kulsos"), "kulsos@example.org"
        )
        self.assertContains(
            self.get(self.staff, "directory", q="kulsos"), "kulsos@example.org"
        )
        person = ("directory-person", self.outsider.pk)
        self.assertEqual(self.get(self.other, *person).status_code, 404)
        self.assertEqual(self.get(self.staff, *person).status_code, 200)
        detail = self.get(self.other, "group-detail", "manual-studio")
        self.assertContains(detail, "Külsős Kata")
        self.assertNotContains(detail, "kulsos@example.org")

    def test_short_queries_return_nothing(self):
        self.assertNotContains(self.get(self.other, "directory", q="é"), "Minta Éva")
        response = self.get(self.other, "people-suggestions", q="é")
        self.assertEqual(response.json(), {"people": []})

    def test_suggestions(self):
        response = self.get(self.other, "people-suggestions", q="eva")
        [person] = response.json()["people"]
        self.assertEqual(
            person,
            {
                "email": self.student.email,
                "name": "Minta Éva",
                "detail": self.student.student_profile.osztaly,
                "picture": self.student.profile_picture,
            },
        )

    def test_lists_show_the_persons_own_picture(self):
        CustomUser.objects.filter(pk=self.student.pk).update(
            profile_picture_allowed=True, profile_picture_url="https://example.org/eva.png"
        )
        for name, args, query in (
            ("directory", (), {"q": "eva"}),
            ("group-detail", ("manual-studio",), {}),
        ):
            with self.subTest(name):
                response = self.get(self.other, name, *args, **query)
                self.assertContains(response, 'src="https://example.org/eva.png"')

    def test_unlisted_membership_is_shown_only_to_the_groups_people(self):
        self.role.assignments.create(user=self.student)
        for viewer, visible in (
            (self.other, False),
            (self.manager, True),
            (self.student, True),
            (self.staff, True),
        ):
            with self.subTest(viewer=viewer.email):
                response = self.get(viewer, "directory-person", self.student.pk)
                check = self.assertContains if visible else self.assertNotContains
                check(response, reverse("group-detail", args=["manual-studio"]))
                check(response, "Stúdió – Stúdióvezető")

    def test_landing_lists_public_school_roles(self):
        self.principal.assignments.create(user=self.manager)
        InstitutionalRole.objects.create(name="Belső felelős", slug="belso")
        response = self.get(self.student, "directory")
        self.assertContains(response, "Intézményvezető")
        self.assertContains(response, "Vezető Vera")
        self.assertNotContains(response, "Belső felelős")


class GroupPageTests(DirectoryUITestCase):
    def test_accented_names_are_in_alphabetical_order(self):
        for last_name in ("Zöld", "Árvai", "Bíró"):
            self.group.members.add(
                CustomUser.objects.create_user(
                    email=f"{len(last_name)}{ord(last_name[0])}@szlgbp.hu", last_name=last_name
                )
            )
        rows = self.get(self.student, "group-detail", "manual-studio").context["members"]
        names = [row["name"].split()[0] for row in rows]
        self.assertEqual(names, ["Árvai", "Bíró", "Külsős", "Minta", "Zöld"])

    def test_unlisted_groups_are_found_only_by_search(self):
        self.assertNotContains(self.get(self.other, "groups"), "Stúdió")
        self.assertContains(self.get(self.other, "groups", q="studio"), "Stúdió")
        self.assertContains(self.get(self.student, "groups"), "Stúdió")

    def test_detail_shows_leaders_and_implied_members(self):
        self.role.assignments.create(user=self.other)
        response = self.get(self.student, "group-detail", "manual-studio")
        self.assertEqual(response.context["leaders"][0]["title"], "Stúdióvezető")
        self.assertEqual(response.context["page"].paginator.count, 3)
        self.assertNotContains(response, self.manage_url)

    def test_classes_are_ordered_by_grade(self):
        year = timezone.localdate().year - (timezone.localdate().month < 9)
        SchoolClass.objects.all().delete()
        StudentProfile.objects.all().delete()
        for start_year, section in (
            (year - 9, "B"), (year - 1, "B"), (year, "B"), (year - 1, "A"), (year, "A"),
        ):
            SchoolClass.objects.create(start_year=start_year, section=section)
        sections = dict(self.get(self.student, "groups").context["group_sections"])
        self.assertEqual(
            [group.school_class.name for group in sections["Osztályok"]],
            ["KNYA", "9. A", "9. B", "10. B", f"{year - 9}B"],
        )

    def test_role_and_class_pages_open(self):
        self.get(self.student, "groups")
        for key in (
            "szerepkor-intezmenyvezeto",
            "szerepkor-studio:studiovezeto",
            "osztaly-2023-f-diakok",
            "smart-student",
        ):
            with self.subTest(key):
                self.assertEqual(
                    self.get(self.student, "group-detail", key).status_code, 200
                )
        for key in ("manual-nincs", "szerepkor-nincs", "ismeretlen"):
            with self.subTest(key):
                self.assertEqual(
                    self.get(self.student, "group-detail", key).status_code, 404
                )

    def test_creating_a_group(self):
        self.client.force_login(self.student)
        response = self.client.post(
            reverse("group-new"), {"name": "Stúdió", "is_public": "on"}
        )
        group = ManualGroup.objects.get(slug="studio-2")
        self.assertRedirects(response, reverse("group-manage", args=["manual-studio-2"]))
        self.assertEqual(group.created_by, self.student)
        self.assertEqual(list(group.managers.all()), [self.student])
        self.assertFalse(group.is_public)
        self.assertFalse(group.members.exists())

    def test_parent_needs_management_rights(self):
        self.client.force_login(self.student)
        data = {"name": "Alcsoport", "parent": self.group.pk}
        self.assertEqual(self.client.post(reverse("group-new"), data).status_code, 200)
        self.assertFalse(ManualGroup.objects.filter(name="Alcsoport").exists())
        self.client.force_login(self.manager)
        self.client.post(reverse("group-new"), data)
        self.assertEqual(ManualGroup.objects.get(name="Alcsoport").parent, self.group)

    def test_details_keep_the_key_and_only_staff_can_publish(self):
        data = {"name": "Stúdiósok", "description": "", "is_public": "on"}
        self.act(self.manager, "details", **data)
        self.group.refresh_from_db()
        self.assertEqual((self.group.name, self.group.slug), ("Stúdiósok", "studio"))
        self.assertFalse(self.group.is_public)
        self.act(self.staff, "details", **data)
        self.group.refresh_from_db()
        self.assertTrue(self.group.is_public)


class GroupManageTests(DirectoryUITestCase):
    def test_members_can_be_added_and_removed(self):
        self.act(self.manager, "add-member", person=self.other.email.upper())
        self.assertIn(self.other, self.group.members.all())
        self.act(self.manager, "remove-member", person=self.other.pk)
        self.assertNotIn(self.other, self.group.members.all())
        self.act(
            self.manager,
            "add-members",
            people=f"Másik Máté <{self.other.email}>;\n{self.staff.email}",
        )
        self.assertEqual(self.group.members.count(), 4)

    def test_unknown_outside_and_shared_accounts_cannot_be_added(self):
        mailbox = CustomUser.objects.create_user(
            email="studio@szlgbp.hu", is_group_mailbox=True
        )
        self.group.members.clear()
        for email in ("nincs@szlgbp.hu", self.outsider.email, mailbox.email, "Minta Éva"):
            with self.subTest(email):
                response = self.act(self.manager, "add-member", person=email)
                self.assertContains(response, "flash error")
        self.act(self.manager, "add-members", people=f"{self.other.email} nincs@szlgbp.hu")
        self.assertFalse(self.group.members.exists())

    def test_managers(self):
        self.act(self.manager, "add-manager", person=self.other.email)
        response = self.act(self.other, "remove-manager", person=self.other.pk)
        self.assertRedirects(response, reverse("group-detail", args=["manual-studio"]))
        self.assertEqual(self.get(self.manager, "group-manage", "manual-studio").status_code, 200)

    def test_managers_cannot_publish_or_change_public_roles(self):
        self.act(
            self.manager,
            "create-role",
            **{"new-role-name": "Hangosító", "new-role-is_public": "on", "new-role-is_required": "on"},
        )
        role = InstitutionalRole.objects.get(slug="hangosito")
        self.assertEqual((role.group, role.is_public, role.is_required), (self.group, False, False))
        self.act(
            self.staff,
            "edit-role",
            role=role.pk,
            **{f"role-{role.pk}-name": "Hangmester", f"role-{role.pk}-is_public": "on"},
        )
        role.refresh_from_db()
        self.assertEqual((role.name, role.slug, role.is_public), ("Hangmester", "hangosito", True))
        for action in ("edit-role", "delete-role"):
            with self.subTest(action):
                self.assertEqual(
                    self.act(self.manager, action, role=role.pk).status_code, 403
                )
        self.assign(self.manager, role, self.other)
        self.assertEqual(role.current_holders().get(), self.other)

    def test_role_periods(self):
        today = timezone.localdate()
        self.assign(self.manager, self.role, self.other, starts_on=today - timedelta(days=9))
        assignment = RoleAssignment.objects.get()
        self.assertEqual(assignment.assigned_by, self.manager)

        response = self.assign(self.manager, self.role, self.other, starts_on=today)
        self.assertContains(response, "már betölti a szerepkört")
        self.assertEqual(RoleAssignment.objects.count(), 1)

        def end(day):
            return self.act(
                self.manager,
                "end-assignment",
                assignment=assignment.pk,
                **{f"end-{assignment.pk}-ends_on": day},
            )

        self.assertContains(end(today - timedelta(days=10)), "nem lehet korábbi")
        response = end(today - timedelta(days=1))
        self.assertContains(response, "Korábbi betöltők (1)")
        self.assertFalse(self.role.current_holders().exists())
        self.assertTrue(RoleAssignment.objects.exists())

    def test_history_is_kept_but_todays_mistake_can_be_deleted(self):
        assignment = self.role.assignments.create(user=self.other)
        old = self.role.assignments.create(user=self.student)
        RoleAssignment.objects.filter(pk=old.pk).update(
            created_at=timezone.now() - timedelta(days=3)
        )
        for item in (assignment, old):
            self.act(self.manager, "delete-assignment", assignment=item.pk)
        self.assertEqual(RoleAssignment.objects.get(), old)
        self.act(self.manager, "delete-role", role=self.role.pk)
        self.assertTrue(InstitutionalRole.objects.filter(pk=self.role.pk).exists())
        old.delete()
        self.act(self.manager, "delete-role", role=self.role.pk)
        self.assertFalse(InstitutionalRole.objects.filter(pk=self.role.pk).exists())

    def test_other_groups_and_school_roles_are_out_of_reach(self):
        assignment = self.principal.assignments.create(user=self.other)
        self.assertEqual(
            self.assign(self.manager, self.principal, self.manager).status_code, 404
        )
        for action in ("end-assignment", "delete-assignment"):
            response = self.act(self.manager, action, assignment=assignment.pk)
            self.assertEqual(response.status_code, 404)
        self.assertEqual(self.act(self.manager, "nincs-ilyen").status_code, 400)


class DirectoryManageTests(DirectoryUITestCase):
    def test_school_roles(self):
        response = self.get(self.staff, "directory-manage")
        self.assertEqual(len(response.context["missing_roles"]), 2)
        self.assign(self.staff, self.principal, self.manager, self.staff_url)
        self.assertEqual(self.principal.current_holders().get(), self.manager)
        response = self.get(self.staff, "directory-manage")
        self.assertEqual(len(response.context["missing_roles"]), 1)
        self.assertEqual(
            self.assign(self.staff, self.role, self.other, self.staff_url).status_code, 404
        )

    def test_class_teachers(self):
        self.assertEqual(
            self.get(self.staff, "directory-manage").context["missing_class_count"], 1
        )
        school_class = SchoolClass.objects.get(start_year=2023, section="F")
        TeacherProfile.objects.create(user=self.manager)
        url = reverse("class-manage", args=[school_class.pk])
        self.client.post(url, {"homeroom_teacher": self.student.pk})
        school_class.refresh_from_db()
        self.assertIsNone(school_class.homeroom_teacher)
        self.client.post(url, {"homeroom_teacher": self.manager.pk})
        detail = self.get(self.student, "group-detail", "osztaly-2023-f-diakok")
        self.assertEqual(detail.context["leaders"][0]["title"], "Osztályfőnök")
        self.act(self.staff, "create-class", self.staff_url, start_year=2024, section="b")
        self.assertTrue(SchoolClass.objects.filter(start_year=2024, section="B").exists())

    def test_mailboxes(self):
        mailbox = CustomUser.objects.create_user(email="studio@szlgbp.hu")
        self.act(self.staff, "mark-mailbox", self.staff_url, person=mailbox.email)
        self.act(
            self.staff,
            "link-mailbox",
            self.staff_url,
            mailbox=mailbox.pk,
            group_key="manual-studio",
        )
        link = GroupMailboxAssociation.objects.get()
        self.assertContains(
            self.get(self.student, "group-detail", "manual-studio"), mailbox.email
        )
        self.act(self.staff, "unmark-mailbox", self.staff_url, mailbox=mailbox.pk)
        mailbox.refresh_from_db()
        self.assertTrue(mailbox.is_group_mailbox)
        self.act(self.staff, "unlink-mailbox", self.staff_url, link=link.pk)
        self.act(self.staff, "unmark-mailbox", self.staff_url, mailbox=mailbox.pk)
        mailbox.refresh_from_db()
        self.assertFalse(mailbox.is_group_mailbox)

    def test_role_holders_cannot_become_mailboxes(self):
        self.role.assignments.create(user=self.other)
        self.act(self.staff, "mark-mailbox", self.staff_url, person=self.other.email)
        self.other.refresh_from_db()
        self.assertFalse(self.other.is_group_mailbox)
