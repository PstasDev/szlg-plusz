from django.test import TestCase, override_settings
from django.urls import reverse

from .models import (
    CustomUser,
    GlobalConfig,
    InstitutionalRole,
    ManualGroup,
    StudentProfile,
)


@override_settings(SECURE_SSL_REDIRECT=False)
class EmailSignatureTests(TestCase):
    def setUp(self):
        config = GlobalConfig.get_solo()
        config.school_domain = "@example.org"
        config.save()
        self.user = CustomUser.objects.create_user(
            email="signature@example.org",
            password="test-password-123!",
            first_name="Anna",
            last_name="Minta",
            phone="+36 30 123 4567",
        )

    def test_dashboard_signature_requires_login(self):
        response = self.client.get(reverse("email-signature"))

        self.assertRedirects(
            response,
            f"/login/?next={reverse('email-signature')}",
            fetch_redirect_response=False,
        )

    def test_non_school_users_do_not_see_or_access_signature(self):
        outsider = CustomUser.objects.create_user(
            email="outsider@outside.org",
            password="test-password-123!",
        )
        self.client.force_login(outsider)

        dashboard = self.client.get(reverse("dashboard"))
        signature = self.client.get(reverse("email-signature"))

        self.assertNotContains(dashboard, 'href="/dashboard/email-signature/"')
        self.assertEqual(signature.status_code, 403)

    def test_dashboard_renders_live_signature_controls(self):
        group = ManualGroup.objects.create(
            name="FTV Stábvezető", slug="ftv-stabvezeto", is_public=True
        )
        self.user.manual_groups.add(group)
        self.client.force_login(self.user)

        response = self.client.get(reverse("email-signature"))

        self.assertEqual(response.status_code, 200)
        self.assertTemplateUsed(response, "dashboard_email_signature.html")
        for expected in (
            "E-mail aláírás",
            "FTV Stábvezető",
            "Aláírás másolása (Gmailhez)",
            "HTML kód másolása",
            "Hogyan állítsd be Gmailben?",
            "E-mail-cím · kötelező",
            "Plusz szerepkör / beosztás (opcionális)",
            "Elköszönés",
            "Üdvözlettel,",
            "Köszönettel és üdvözlettel,",
            "signature-closing-select",
            "navigator.clipboard.write",
            '"text/html"',
            str(self.user.public_id),
        ):
            with self.subTest(expected=expected):
                self.assertContains(response, expected)
        self.assertNotContains(response, 'id="signature-show-email"')

    def test_student_status_and_known_class_are_always_included(self):
        student = CustomUser.objects.create_user(
            email="tanulo.23a@example.org",
            password="test-password-123!",
            first_name="Bori",
            last_name="Diák",
        )
        profile = StudentProfile.objects.create(
            user=student, kezdes_eve=2023, szekcio="A"
        )
        self.client.force_login(student)

        response = self.client.get(reverse("email-signature"))

        self.assertContains(response, f"Diák · {profile.osztaly}")
        self.assertContains(response, "E-mail-cím · kötelező")
        self.assertContains(response, student.email)

    def test_public_verification_only_shows_public_groups(self):
        public_group = ManualGroup.objects.create(
            name="Nyilvános stúdió", slug="nyilvanos-studio", is_public=True
        )
        private_group = ManualGroup.objects.create(
            name="Belső csoport", slug="belso-csoport", is_public=False
        )
        role = InstitutionalRole.objects.create(
            name="Média stábvezető", slug="media-stabvezeto", is_public=True
        )
        internal_role = InstitutionalRole.objects.create(
            name="Belső felelős", slug="belso-felelos"
        )
        self.user.manual_groups.add(public_group, private_group)
        role.assignments.create(user=self.user)
        internal_role.assignments.create(user=self.user)

        response = self.client.get(
            reverse("user-verification", kwargs={"public_id": self.user.public_id})
        )

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Minta Anna")
        self.assertContains(response, "Nyilvános stúdió")
        self.assertContains(response, "Média stábvezető · iskolai szerepkör")
        self.assertNotContains(response, "Belső csoport")
        self.assertNotContains(response, "Belső felelős")
        self.assertNotContains(response, self.user.email)
        self.assertContains(response, "központi SZLG+ rendszere hitelesítette")

    def test_badge_tracks_the_current_active_status(self):
        badge_url = reverse(
            "user-verification-badge", kwargs={"public_id": self.user.public_id}
        )

        active_response = self.client.get(badge_url)
        self.assertEqual(active_response.status_code, 200)
        self.assertEqual(
            active_response["Content-Type"].split(";")[0], "image/svg+xml"
        )
        self.assertContains(active_response, "SZLG+ Hitelesített · Aktív tag")

        self.user.is_active = False
        self.user.save(update_fields=["is_active"])
        inactive_response = self.client.get(badge_url)

        self.assertContains(inactive_response, "SZLG+ · Inaktív profil")
        self.assertNotContains(inactive_response, "Verified · Aktív tag")
