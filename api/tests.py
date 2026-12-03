import base64
import hashlib
import json
import re
import shutil
import tempfile
import manage
from datetime import timedelta
from html.parser import HTMLParser
from io import BytesIO
from types import SimpleNamespace
from unittest.mock import patch
from urllib.parse import parse_qs, quote, urlencode, urlparse

from django.conf import settings
from django.contrib.auth.models import Group
from django.core import mail
from django.core.exceptions import ValidationError
from django.core.cache import cache
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import IntegrityError, transaction
from django.test import Client, TestCase, override_settings
from django.utils import timezone
from oauth2_provider.models import AccessToken, Application, RefreshToken
from jwcrypto.jwt import JWT
from PIL import Image

from .auth_challenges import consume_challenge
from .models import (
    ApplicationProfile,
    BrowserAccountToken,
    CustomUser,
    GlobalConfig,
    ManualGroup,
    Passkey,
    StudentProfile,
    TeacherProfile,
    UserAppConnection,
    email_info,
)
from .oauth import SZLGPlusOAuth2Validator
from .scopes import describe_scopes
from .utils import Colors


class RunserverDefaultTests(TestCase):
    def test_runserver_uses_port_8002_when_no_address_was_supplied(self):
        self.assertEqual(
            manage.add_default_runserver_address(["manage.py", "runserver"]),
            ["manage.py", "runserver", "127.0.0.1:8002"],
        )
        self.assertEqual(
            manage.add_default_runserver_address(
                ["manage.py", "runserver", "--noreload"]
            ),
            ["manage.py", "runserver", "--noreload", "127.0.0.1:8002"],
        )

    def test_runserver_respects_explicit_address_and_non_runserver_commands(self):
        args = ["manage.py", "runserver", "0.0.0.0:9000"]
        self.assertEqual(manage.add_default_runserver_address(args), args)
        args = ["manage.py", "migrate"]
        self.assertEqual(manage.add_default_runserver_address(args), args)


class HiddenInputParser(HTMLParser):
    def __init__(self):
        super().__init__()
        self.values = {}
        self.form_action = None
        self.seen_form = False
        self.in_first_form = False

    def handle_starttag(self, tag, attrs):
        attributes = dict(attrs)
        if tag == "form":
            if not self.seen_form:
                self.form_action = attributes.get("action")
                self.seen_form = True
                self.in_first_form = True
            else:
                self.in_first_form = False
            return
        if tag != "input" or not self.in_first_form:
            return
        if attributes.get("type") == "hidden":
            self.values[attributes["name"]] = attributes.get("value", "")

    def handle_endtag(self, tag):
        if tag == "form":
            self.in_first_form = False


class IdentityModelTests(TestCase):
    def setUp(self):
        config = GlobalConfig.get_solo()
        config.school_domain = "@example.org"
        config.save()
        self.user = CustomUser.objects.create_user(
            email="Student@Example.org",
            password="test-password-123",
            first_name="Test",
            last_name="Student",
        )

    def test_email_is_normalized_and_role_profiles_are_smart_groups(self):
        self.assertEqual(self.user.email, "student@example.org")
        self.assertFalse(self.user.is_student)
        StudentProfile.objects.create(user=self.user, om_id="12345")
        self.user.refresh_from_db()
        self.assertTrue(self.user.is_student)
        self.assertEqual(
            self.user.smart_groups,
            {
                "student": True,
                "teacher": False,
                "staff": False,
                "part_time_student": False,
                "computer_test_account": False,
                "group_email": False,
                "teacher_or_school_employee": False,
            },
        )

    def test_nested_manual_group_paths_appear_in_oidc_claims(self):
        parent = ManualGroup.objects.create(name="Stúdiósok", slug="studiosok")
        child = ManualGroup.objects.create(
            name="Betanulók",
            slug="betanulok",
            parent=parent,
        )
        self.user.manual_groups.add(child)
        StudentProfile.objects.create(user=self.user)

        request = SimpleNamespace(
            user=self.user,
            scopes=["openid", "email", "profile", "groups"],
        )
        claims = SZLGPlusOAuth2Validator().get_oidc_claims(None, None, request)

        self.assertEqual(claims["sub"], str(self.user.oidc_subject))
        self.assertEqual(claims["email"], "student@example.org")
        self.assertEqual(claims["smart_groups"]["student"], True)
        self.assertEqual(
            claims["manual_groups"],
            ["studiosok", "studiosok/betanulok"],
        )

    def test_group_claims_require_the_groups_scope(self):
        request = SimpleNamespace(user=self.user, scopes=["openid"])
        claims = SZLGPlusOAuth2Validator().get_oidc_claims(None, None, request)

        self.assertEqual(claims["sub"], str(self.user.oidc_subject))
        self.assertNotIn("smart_groups", claims)
        self.assertNotIn("manual_groups", claims)
        self.assertNotIn("picture", claims)

    def test_profile_picture_claim_uses_profile_scope(self):
        request = SimpleNamespace(user=self.user, scopes=["openid", "profile"])

        claims = SZLGPlusOAuth2Validator().get_oidc_claims(None, None, request)

        self.assertEqual(claims["picture"], self.user.profile_picture)
        self.assertIn("api.dicebear.com/10.x/shadows/svg", claims["picture"])

    def test_profile_picture_permissions_colors_and_stable_placeholder(self):
        for letter, color in {
            "A": "#66bb6a",
            "B": "#ffca28",
            "C": "#ba68c8",
            "D": "#ef5350",
            "E": "#bdbdbd",
            "F": "#5c6bc0",
        }.items():
            with self.subTest(section=letter):
                self.assertEqual(Colors.get_color(letter.lower()), color)
        self.assertEqual(Colors.get_color("unknown"), None)
        self.assertFalse(self.user.is_allowed_to_have_profile_picture)

        placeholder = urlparse(self.user.generated_profile_picture_url)
        placeholder_query = parse_qs(placeholder.query)
        self.assertEqual(placeholder.netloc, "api.dicebear.com")
        self.assertEqual(placeholder.path, "/10.x/shadows/svg")
        self.assertEqual(placeholder_query["seed"], [str(self.user.oidc_subject)])
        self.assertEqual(placeholder_query["backgroundColor"], ["ede3e9"])

        StudentProfile.objects.create(user=self.user, szekcio="a")
        self.user.refresh_from_db()
        student_query = parse_qs(urlparse(self.user.generated_profile_picture_url).query)
        self.assertEqual(student_query["backgroundColor"], ["66bb6a"])
        self.assertEqual(student_query["inkColor"], ["345945"])

        TeacherProfile.objects.create(user=self.user)
        self.user.refresh_from_db()
        teacher_query = parse_qs(urlparse(self.user.generated_profile_picture_url).query)
        self.assertEqual(teacher_query["backgroundColor"], ["d0edec"])
        self.assertEqual(teacher_query["inkColor"], ["345757"])

        self.user.profile_picture_url = "https://images.example/avatar.png"
        self.user.save(update_fields=["profile_picture_url"])
        self.assertNotEqual(self.user.profile_picture, self.user.profile_picture_url)

        self.user.is_superuser = True
        self.assertTrue(self.user.is_allowed_to_have_profile_picture)
        self.assertEqual(self.user.profile_picture, self.user.profile_picture_url)

        self.user.is_superuser = False
        self.user.profile_picture_allowed = True
        self.assertTrue(self.user.is_allowed_to_have_profile_picture)
        self.assertEqual(self.user.profile_picture, self.user.profile_picture_url)

    def test_email_patterns_are_parsed_from_the_local_part(self):
        with patch("api.models.get_school_domain", return_value="@szlgbp.hu"):
            self.assertTrue(email_info("titkarsag@szlgbp.hu").is_group_email)
            self.assertFalse(email_info("minta.anna@szlgbp.hu").is_group_email)
            self.assertTrue(email_info("minta.anna.23af@szlgbp.hu").is_part_time_student)


@override_settings(
    SECURE_SSL_REDIRECT=False,
    SESSION_COOKIE_SECURE=False,
    CSRF_COOKIE_SECURE=False,
)
class LoginAndOIDCTests(TestCase):
    def setUp(self):
        config = GlobalConfig.get_solo()
        config.school_domain = "@example.org"
        config.save()
        self.user = CustomUser.objects.create_user(
            email="student@example.org",
            password="test-password-123",
            first_name="Test",
        )

    def test_password_login_uses_session_and_rejects_external_next_url(self):
        response = self.client.post(
            "/login/password/",
            {
                "email": "STUDENT@example.org",
                "password": "test-password-123",
                "next": "https://attacker.invalid/",
            },
        )

        self.assertRedirects(response, "/login/passkey/offer/", fetch_redirect_response=False)
        self.assertEqual(self.client.session["passkey_promo_next"], "/dashboard/")
        self.assertIn("_auth_user_id", self.client.session)

    def test_invalid_password_does_not_create_session(self):
        response = self.client.post(
            "/login/password/",
            {"email": self.user.email, "password": "wrong-password"},
        )

        self.assertEqual(response.status_code, 401)
        self.assertNotIn("_auth_user_id", self.client.session)
        self.assertContains(response, 'name="password"', status_code=401)

    def test_login_page_separates_the_email_and_password_steps(self):
        email_step = self.client.get("/login/")

        self.assertContains(email_step, 'name="step" value="password"')
        self.assertContains(email_step, 'id="email"')
        self.assertNotContains(email_step, 'name="password"')

        password_step = self.client.get(
            "/login/",
            {"step": "password", "email": self.user.email, "next": "/dashboard/"},
        )

        self.assertContains(password_step, 'type="password"')
        self.assertContains(password_step, f'value="{self.user.email}"')
        self.assertContains(password_step, "Jelszó megjelenítése")

    def test_login_page_and_discovery_document_are_available(self):
        self.assertEqual(self.client.get("/login/").status_code, 200)
        metadata = self.client.get("/o/.well-known/openid-configuration")
        self.assertEqual(metadata.status_code, 200)
        self.assertIn("/o/authorize/", metadata.json()["authorization_endpoint"])
        self.assertIn("/o/token/", metadata.json()["token_endpoint"])

    def test_passkey_login_options_do_not_disclose_account_existence(self):
        responses = []
        for email in ("student@example.org", "missing@example.org"):
            responses.append(
                self.client.post(
                    "/login/passkey/options/",
                    data=json.dumps({"email": email}),
                    content_type="application/json",
                ).json()
            )

        self.assertEqual(
            responses[0]["options"]["allowCredentials"],
            responses[1]["options"]["allowCredentials"],
        )
        self.assertEqual(responses[0]["options"]["allowCredentials"], [])
        key = f"passkey:authentication:{responses[0]['challenge_id']}"
        self.assertIsNotNone(consume_challenge(key))
        self.assertIsNone(consume_challenge(key))

    def test_authenticated_user_can_start_discoverable_passkey_registration(self):
        self.client.force_login(self.user)
        response = self.client.post(
            "/account/passkeys/register/options/",
            data="{}",
            content_type="application/json",
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.json()["authenticatorSelection"]["residentKey"],
            "required",
        )
        self.assertEqual(
            response.json()["authenticatorSelection"]["userVerification"],
            "required",
        )

    def test_custom_user_can_be_administered(self):
        self.user.is_staff = True
        self.user.is_superuser = True
        self.user.save(update_fields=["is_staff", "is_superuser"])
        self.client.force_login(self.user)

        response = self.client.get("/admin/api/customuser/add/")

        self.assertEqual(response.status_code, 200)

    def test_authorization_code_pkce_returns_signed_id_token_with_custom_claims(self):
        StudentProfile.objects.create(user=self.user)
        group = ManualGroup.objects.create(name="Stúdiósok", slug="studiosok")
        self.user.manual_groups.add(group)
        application = Application.objects.create(
            name="SZLG+ client test",
            user=self.user,
            client_type=Application.CLIENT_PUBLIC,
            authorization_grant_type=Application.GRANT_AUTHORIZATION_CODE,
            redirect_uris="https://client.example/callback",
            algorithm=Application.RS256_ALGORITHM,
        )
        verifier = "test-verifier-which-is-long-enough-for-pkce-0123456789"
        challenge = base64.urlsafe_b64encode(
            hashlib.sha256(verifier.encode()).digest()
        ).rstrip(b"=").decode("ascii")
        authorization = {
            "response_type": "code",
            "client_id": application.client_id,
            "redirect_uri": "https://client.example/callback",
            "scope": "openid profile email groups",
            "state": "test-state",
            "nonce": "test-nonce",
            "code_challenge": challenge,
            "code_challenge_method": "S256",
        }
        self.client.force_login(self.user)
        consent = self.client.get(f"/o/authorize/?{urlencode(authorization)}")
        self.assertEqual(consent.status_code, 200)
        form_parser = HiddenInputParser()
        form_parser.feed(consent.content.decode())
        self.assertEqual(
            form_parser.form_action,
            f"/o/authorize/?{urlencode(authorization)}",
        )
        self.assertEqual(
            {
                key: form_parser.values.get(key)
                for key in ("redirect_uri", "scope", "client_id", "response_type")
            },
            {
                "redirect_uri": authorization["redirect_uri"],
                "scope": authorization["scope"],
                "client_id": application.client_id,
                "response_type": "code",
            },
        )
        failed_approval = self.client.post(
            form_parser.form_action,
            {"allow": "true"},
        )
        self.assertEqual(failed_approval.status_code, 200)
        self.assertContains(
            failed_approval,
            "A jóváhagyási kérés adatai nem voltak érvényesek.",
        )
        recovery_parser = HiddenInputParser()
        recovery_parser.feed(failed_approval.content.decode())
        self.assertEqual(recovery_parser.form_action, form_parser.form_action)
        self.assertEqual(
            {
                key: recovery_parser.values.get(key)
                for key in (
                    "redirect_uri",
                    "scope",
                    "client_id",
                    "response_type",
                    "state",
                    "nonce",
                    "code_challenge",
                    "code_challenge_method",
                )
            },
            {
                key: form_parser.values[key]
                for key in (
                    "redirect_uri",
                    "scope",
                    "client_id",
                    "response_type",
                    "state",
                    "nonce",
                    "code_challenge",
                    "code_challenge_method",
                )
            },
        )
        approval = self.client.post(
            recovery_parser.form_action,
            {**recovery_parser.values, "allow": "true"},
        )
        self.assertEqual(approval.status_code, 302)
        authorization_code = parse_qs(urlparse(approval["Location"]).query)["code"][0]

        config = GlobalConfig.get_solo()
        config.oidc_access_token_lifetime_seconds = 600
        config.oidc_id_token_lifetime_seconds = 900
        config.save(
            update_fields=[
                "oidc_access_token_lifetime_seconds",
                "oidc_id_token_lifetime_seconds",
            ]
        )
        token_request_started = timezone.now()
        token_response = self.client.post(
            "/o/token/",
            {
                "grant_type": "authorization_code",
                "code": authorization_code,
                "redirect_uri": authorization["redirect_uri"],
                "client_id": application.client_id,
                "code_verifier": verifier,
            },
        )
        self.assertEqual(token_response.status_code, 200, token_response.content)
        body = token_response.json()
        self.assertIn("access_token", body)
        self.assertIn("id_token", body)
        self.assertEqual(body["expires_in"], 600)
        access_token = AccessToken.objects.filter(
            user=self.user,
            application=application,
        ).latest("created")
        self.assertAlmostEqual(
            (access_token.expires - token_request_started).total_seconds(),
            600,
            delta=2,
        )

        signed_id_token = JWT(key=application.jwk_key, jwt=body["id_token"])
        claims = json.loads(signed_id_token.claims)
        self.assertAlmostEqual(claims["exp"] - claims["iat"], 900, delta=1)
        self.assertEqual(claims["aud"], application.client_id)
        self.assertEqual(claims["nonce"], "test-nonce")
        self.assertIn("api.dicebear.com/10.x/shadows/svg", claims["picture"])
        self.assertTrue(claims["smart_groups"]["student"])
        self.assertEqual(claims["manual_groups"], ["studiosok"])


@override_settings(
    SECURE_SSL_REDIRECT=False,
    SESSION_COOKIE_SECURE=False,
    CSRF_COOKIE_SECURE=False,
    EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend",
)
class RegistrationTests(TestCase):
    PASSWORD = "Evergreen-Password-47!"

    def setUp(self):
        cache.clear()
        config = GlobalConfig.get_solo()
        config.school_domain = "@szlgbp.hu"
        config.passkey_prompt_frequency = GlobalConfig.LoginPromptFrequency.NEVER
        config.save()

    def _registration_data(self, **overrides):
        values = {
            "email": "external@example.org",
            "first_name": "Anna",
            "last_name": "Minta",
            "password1": self.PASSWORD,
            "password2": self.PASSWORD,
            "privacy_consent": "on",
        }
        values.update(overrides)
        return values

    def test_privacy_policy_is_available_on_landing_login_registration_and_standalone_page(self):
        for path in ("/", "/login/", "/register/", "/adatvedelem/"):
            with self.subTest(path=path):
                response = self.client.get(path)
                self.assertEqual(response.status_code, 200)
                self.assertContains(response, "Kőbányai Szent László Gimnázium")
        self.assertContains(self.client.get("/"), "Adatvédelmi irányelvek")
        for path in ("/login/", "/register/", "/adatvedelem/"):
            with self.subTest(privacy_link=path):
                self.assertContains(self.client.get(path), "Adatkezelési tájékoztató")

    def test_updated_privacy_policy_shows_revision_date_and_new_sections(self):
        response = self.client.get("/adatvedelem/")

        self.assertEqual(response.status_code, 200)
        for text in (
            "Utoljára módosítva:",
            "2026.11.01.",
            "2026. október 31. napjától",
            "api.dicebear.com",
            "profilkép URL-jét",
            "Balla Botond",
            "3. A kezelt adatok köre és az alkalmazások",
            "6. Integrációk, Fejlesztői Irányelvek és Adatfeldolgozók",
            "8. Adatbiztonság és Incidenskezelés",
            "10. Jogérvényesítési lehetőségek",
        ):
            with self.subTest(text=text):
                self.assertContains(response, text)

    def test_terms_of_service_page_is_public_and_linked(self):
        response = self.client.get("/aszf/")

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'href="/aszf/"')
        for section in (
            "Regisztráció és Felhasználói kategóriák",
            "Felhasználói kötelezettségek és Szankciók",
            "3.1. Büfé rendelés",
            "3.2. Pólórendelés",
            "Szerzői jogok és Tartalomkezelés",
            "Moderáció és Tartalmi felelősség",
            "Felelősségkorlátozás és Rendelkezésre állás",
            "SZLG+ SSO Integráció és Személyes Adatok Kezelése",
            "Fizetős rendszerekbe történő integráció tilalma",
        ):
            with self.subTest(section=section):
                self.assertContains(response, section)

    def test_dpia_is_public_and_lists_apps_covered_by_szlg_terms(self):
        owner = CustomUser.objects.create_user(
            email="dpia-owner@example.org", password="Dpia-Test-Password-123!"
        )
        covered_application = Application.objects.create(
            name="DPIA hatályú app",
            user=owner,
            client_type=Application.CLIENT_CONFIDENTIAL,
            authorization_grant_type=Application.GRANT_AUTHORIZATION_CODE,
            redirect_uris="https://dpia.example.org/callback/",
            algorithm=Application.RS256_ALGORITHM,
        )
        ApplicationProfile.objects.create(
            application=covered_application,
            developer="SZLG",
            short_description="DPIA tesztalkalmazás",
            uses_szlg_terms_of_service=True,
        )
        other_application = Application.objects.create(
            name="Saját ÁSZF-es app",
            user=owner,
            client_type=Application.CLIENT_CONFIDENTIAL,
            authorization_grant_type=Application.GRANT_AUTHORIZATION_CODE,
            redirect_uris="https://other.example.org/callback/",
            algorithm=Application.RS256_ALGORITHM,
        )
        ApplicationProfile.objects.create(
            application=other_application,
            developer="SZLG",
            short_description="Nem része a központi ÁSZF hatályának",
            uses_szlg_terms_of_service=False,
        )

        response = self.client.get("/dpia/")

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'href="/dpia/"')
        self.assertContains(response, "DPIA hatályú app")
        self.assertNotContains(response, "Saját ÁSZF-es app")
        self.assertContains(self.client.get("/"), 'href="/dpia/"')
        self.assertNotContains(self.client.get("/login/"), 'href="/dpia/"')

    def test_registration_requires_policy_consent(self):
        response = self.client.post(
            "/register/", self._registration_data(privacy_consent="")
        )

        self.assertEqual(response.status_code, 200)
        self.assertFalse(CustomUser.objects.filter(email="external@example.org").exists())
        self.assertContains(response, "hozzájárulok a regisztrációhoz szükséges adatkezeléshez")

    def test_new_account_is_inactive_until_email_confirmation(self):
        response = self.client.post("/register/", self._registration_data())

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Megerősítő levelet küldtünk")
        user = CustomUser.objects.get(email="external@example.org")
        self.assertFalse(user.is_active)
        self.assertFalse(user.email_verified)
        self.assertIsNotNone(user.privacy_consent_at)
        self.assertTrue(user.check_password(self.PASSWORD))
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].to, [user.email])
        html_body, mime_type = mail.outbox[0].alternatives[0]
        self.assertEqual(mime_type, "text/html")
        self.assertIn("E-mail-cím megerősítése", html_body)
        self.assertIn("background-color:#f7f8f4", html_body)

        denied = self.client.post(
            "/login/password/", {"email": user.email, "password": self.PASSWORD}
        )
        self.assertEqual(denied.status_code, 401)
        self.assertNotIn("_auth_user_id", self.client.session)

        confirmation_path = re.search(
            r"/email/confirm/([^/\s]+)", mail.outbox[0].body
        ).group(0) + "/"
        preview = self.client.get(confirmation_path)
        self.assertEqual(preview.status_code, 200)
        user.refresh_from_db()
        self.assertFalse(user.is_active, "Opening the link alone must not activate accounts.")

        confirmed = self.client.post(confirmation_path)
        self.assertRedirects(confirmed, "/email/confirmed/", fetch_redirect_response=False)
        user.refresh_from_db()
        self.assertTrue(user.is_active)
        self.assertTrue(user.email_verified)

        login_response = self.client.post(
            "/login/password/", {"email": user.email, "password": self.PASSWORD}
        )
        self.assertEqual(login_response.status_code, 302)
        self.assertIn("_auth_user_id", self.client.session)

    def test_school_domain_registration_redirects_to_school_account_flow(self):
        contact = CustomUser.objects.create_user(
            email="admin@example.org", first_name="Attila", last_name="Admin"
        )
        GlobalConfig.get_solo().administrator_contacts.add(contact)

        response = self.client.post(
            "/register/",
            self._registration_data(email="diak.23a@SZLGBP.HU"),
        )

        self.assertRedirects(
            response,
            "/account/school/",
            fetch_redirect_response=False,
        )
        setup = self.client.get(response["Location"])
        self.assertContains(setup, "Iskolai fiókom van és még nincs jelszavam")
        self.assertContains(setup, 'value="diak.23a@szlgbp.hu"')
        self.assertFalse(CustomUser.objects.filter(email__iexact="diak.23a@szlgbp.hu").exists())
        self.assertEqual(len(mail.outbox), 0)

    def test_registration_does_not_create_a_duplicate_for_an_existing_user(self):
        existing = CustomUser.objects.create_user(
            email="external@example.org", password=self.PASSWORD
        )

        response = self.client.post(
            "/register/", self._registration_data(email="EXTERNAL@example.org")
        )

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Ehhez az e-mail-címhez már tartozik fiók")
        self.assertEqual(CustomUser.objects.filter(email__iexact=existing.email).count(), 1)
        self.assertEqual(len(mail.outbox), 0)

    def test_resend_sends_only_for_pending_self_service_registrations(self):
        pending = CustomUser.objects.create_user(
            email="pending@example.org",
            password=self.PASSWORD,
            is_active=False,
            privacy_consent_at=timezone.now(),
        )
        existing = CustomUser.objects.create_user(email="old@example.org", is_active=False)

        response = self.client.post(
            "/email/confirm/resend/", {"email": pending.email}
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].to, [pending.email])

        self.client.post("/email/confirm/resend/", {"email": existing.email})
        self.assertEqual(len(mail.outbox), 1)


@override_settings(
    SECURE_SSL_REDIRECT=False,
    SESSION_COOKIE_SECURE=False,
    CSRF_COOKIE_SECURE=False,
)
class ConsentScreenTests(TestCase):
    def setUp(self):
        config = GlobalConfig.get_solo()
        config.school_domain = "@example.org"
        config.save()
        self.user = CustomUser.objects.create_user(
            email="student@example.org",
            password="test-password-123",
        )
        self.application = Application.objects.create(
            name="Igazoláskezelő",
            user=self.user,
            client_type=Application.CLIENT_PUBLIC,
            authorization_grant_type=Application.GRANT_AUTHORIZATION_CODE,
            redirect_uris="https://client.example/callback",
            algorithm=Application.RS256_ALGORITHM,
        )
        self.authorize_url = "/o/authorize/?" + urlencode(
            {
                "response_type": "code",
                "client_id": self.application.client_id,
                "redirect_uri": "https://client.example/callback",
                "scope": "openid profile email groups",
                "state": "s",
                "nonce": "n",
                "code_challenge": "c" * 43,
                "code_challenge_method": "S256",
            }
        )
        self.client.force_login(self.user)

    def test_consent_screen_shows_app_profile_and_hungarian_scopes(self):
        ApplicationProfile.objects.create(
            application=self.application,
            developer="Balla Botond",
            short_description="Az F-tagozat Igazoláskezelő webappja",
            logo="app-logos/igazolas.png",
        )

        response = self.client.get(self.authorize_url)

        self.assertContains(response, "Igazoláskezelő")
        self.assertContains(response, "Az F-tagozat Igazoláskezelő webappja")
        self.assertContains(response, "Balla Botond")
        self.assertContains(response, "/media/app-logos/igazolas.png")
        for title in ("Személyazonosítás", "Alapadatok", "E-mail-cím", "Iskolai csoportok és szerepek"):
            self.assertContains(response, title)
        self.assertNotContains(response, "Telefonszám")

    def test_consent_screen_works_without_app_profile(self):
        response = self.client.get(self.authorize_url)

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Igazoláskezelő")
        self.assertContains(
            response, "Bejelentkezés az Igazoláskezelő szolgáltatásba"
        )
        self.assertNotContains(response, "Fejlesztő:")

    def test_consent_screen_displays_the_signed_in_users_profile_picture(self):
        self.user.profile_picture_allowed = True
        self.user.profile_picture_url = "https://images.example/avatar.png"
        self.user.save(update_fields=["profile_picture_allowed", "profile_picture_url"])

        response = self.client.get(self.authorize_url)

        self.assertContains(response, 'src="https://images.example/avatar.png"')
        self.assertContains(response, "data-avatar-image")
        self.assertContains(response, "avatar-initials")

    def test_pages_are_dark_by_default(self):
        self.client.logout()

        response = self.client.get("/login/")

        self.assertContains(response, 'data-theme="dark"')

    def test_unknown_scope_gets_a_generic_hungarian_description(self):
        details = describe_scopes(["openid", "custom"])

        self.assertEqual(details[0]["title"], "Személyazonosítás")
        self.assertEqual(details[1]["title"], "custom")
        self.assertIn("Az alkalmazás", details[1]["description"])


def _png_upload(name="logo.png", size=(64, 64), fmt="PNG"):
    buffer = BytesIO()
    Image.new("RGB", size, (168, 110, 67)).save(buffer, format=fmt)
    content_type = {"PNG": "image/png", "JPEG": "image/jpeg", "GIF": "image/gif"}[fmt]
    return SimpleUploadedFile(name, buffer.getvalue(), content_type=content_type)


@override_settings(
    SECURE_SSL_REDIRECT=False,
    SESSION_COOKIE_SECURE=False,
    CSRF_COOKIE_SECURE=False,
    EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend",
)
class DashboardTests(TestCase):
    def setUp(self):
        config = GlobalConfig.get_solo()
        config.school_domain = "@example.org"
        config.save()
        self.media_root = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.media_root, ignore_errors=True)
        media = override_settings(MEDIA_ROOT=self.media_root)
        media.enable()
        self.addCleanup(media.disable)

        self.user = CustomUser.objects.create_user(
            email="student@example.org",
            password="old-password-123!x",
            first_name="Anna",
            last_name="Minta",
        )
        self.other = CustomUser.objects.create_user(
            email="other@example.org", password="other-password-123!x"
        )
        self.client.force_login(self.user)

    def _create_application(self, user, **overrides):
        values = {
            "name": "Teszt app",
            "user": user,
            "client_type": Application.CLIENT_CONFIDENTIAL,
            "authorization_grant_type": Application.GRANT_AUTHORIZATION_CODE,
            "redirect_uris": "https://client.example/callback",
            "algorithm": Application.RS256_ALGORITHM,
        }
        values.update(overrides)
        return Application.objects.create(**values)

    def _app_post(self, **overrides):
        data = {
            "name": "Új app",
            "short_description": "Egy rövid leírás",
            "developer": "Fejlesztő Feri",
            "client_type": Application.CLIENT_CONFIDENTIAL,
            "redirect_uris": "https://client.example/callback",
        }
        data.update(overrides)
        return self.client.post("/apps/new/", data)

    def test_dashboard_requires_login(self):
        self.client.logout()

        response = self.client.get("/dashboard/")

        self.assertRedirects(
            response,
            "/login/?next=/dashboard/",
            fetch_redirect_response=False,
        )

    def test_landing_page_and_docs_are_public(self):
        landing = self.client.get("/")
        docs = self.client.get("/docs/")
        developers = self.client.get("/fejlesztoknek/")

        self.assertEqual(landing.status_code, 200)
        self.assertContains(landing, "Dashboard megnyitása")
        self.assertContains(landing, "Egyetlen fiók.")
        self.assertContains(landing, "Belépés jelkulccsal")
        self.assertContains(landing, "Jelkulcsos belépés, jelszó nélkül")
        self.assertContains(landing, "Informatika tagozatos diákoknak")
        self.assertNotContains(landing, "Fokozatos bevezetés")
        self.assertNotContains(landing, "Az SZLG+ ökoszisztéma bővül.")
        self.assertEqual(docs.status_code, 200)
        self.assertContains(docs, "Mi az az SZLG+?")
        self.assertContains(docs, "Fejlesztőknek")
        self.assertContains(docs, "Útmutató felhasználóknak")
        self.assertContains(docs, "SZLG+ adminisztrátoroknak")
        self.assertContains(docs, "Alkalmazásfejlesztőknek")
        self.assertContains(docs, "SZLG+ fejlesztőknek")
        for path, title in (
            ("/docs/felhasznalok/", "Útmutató felhasználóknak"),
            ("/docs/adminisztratorok/", "Útmutató SZLG+ adminisztrátoroknak"),
            ("/docs/alkalmazas-fejlesztok/", "Útmutató alkalmazásfejlesztőknek"),
            ("/docs/szlg-fejlesztok/", "Útmutató SZLG+ fejlesztőknek"),
        ):
            with self.subTest(path=path):
                page = self.client.get(path)
                self.assertEqual(page.status_code, 200)
                self.assertContains(page, title)
        self.assertEqual(developers.status_code, 200)
        for detail in (
            "Te építed az appot.",
            "informatika tagozatos",
            "Authorization Code",
            "PKCE",
            "RS256",
            "application_group_access",
            "kreatív energiádat",
        ):
            with self.subTest(developer_detail=detail):
                self.assertContains(developers, detail)

    def test_landing_shows_login_cta_for_signed_out_users(self):
        self.client.logout()

        response = self.client.get("/")
        developers = self.client.get("/fejlesztoknek/")

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Bejelentkezés")
        self.assertContains(response, 'href="/login/"')
        self.assertEqual(developers.status_code, 200)
        self.assertContains(developers, 'href="/login/?next=/apps/new/"')

    def test_signed_out_404_uses_the_public_error_page(self):
        self.client.logout()

        with self.settings(DEBUG=False):
            response = self.client.get("/this-page-does-not-exist/")

        self.assertEqual(response.status_code, 404)
        self.assertTemplateUsed(response, "portal/404.html")
        self.assertContains(response, "Ezt az oldalt nem találjuk.", status_code=404)

    def test_anonymous_dashboard_404_uses_the_public_error_page(self):
        self.client.logout()

        with self.settings(DEBUG=False):
            response = self.client.get("/apps/not-a-number/")

        self.assertEqual(response.status_code, 404)
        self.assertTemplateUsed(response, "portal/404.html")

    def test_authenticated_dashboard_404_uses_the_dashboard_error_page(self):
        with self.settings(DEBUG=False):
            response = self.client.get("/apps/999999999/")

        self.assertEqual(response.status_code, 404)
        self.assertTemplateUsed(response, "dashboard/404.html")
        self.assertContains(response, self.user.email, status_code=404)
        self.assertContains(response, "Vissza a Dashboardra", status_code=404)

    def test_dashboard_shows_the_account_profile(self):
        response = self.client.get("/dashboard/")

        self.assertContains(response, "Profil")
        self.assertContains(response, self.user.email)
        self.assertNotContains(response, "Kit keresel?")

    def test_profile_shows_all_stored_data_read_only(self):
        self.user.phone = "+36 1 234"
        self.user.save()
        StudentProfile.objects.create(user=self.user, om_id="7000012345")
        school_group = ManualGroup.objects.create(name="Stúdiósok", slug="studiosok")
        self.user.manual_groups.add(school_group)
        circle = Group.objects.create(name="Naplóadminok")
        self.user.groups.add(circle)

        page = self.client.get("/account/profile/")

        for expected in (
            "student@example.org",
            str(self.user.oidc_subject),
            "7000012345",
            "Minta",
            "Anna",
            "+36 1 234",
            "Iskolai csoportok",
            "Stúdiósok",
            "Jogosultsági körök",
            "Naplóadminok",
        ):
            self.assertContains(page, expected)
        self.assertNotContains(page, "<form method=\"post\" novalidate>")

    def test_profile_picture_can_be_updated_only_when_allowed(self):
        denied = self.client.post(
            "/account/profile/picture/",
            {"profile_picture_url": "https://images.example/avatar.png"},
        )
        self.assertEqual(denied.status_code, 403)

        self.user.profile_picture_allowed = True
        self.user.save(update_fields=["profile_picture_allowed"])
        page = self.client.get("/account/profile/")
        self.assertContains(page, "Profilkép URL-je")

        invalid = self.client.post(
            "/account/profile/picture/",
            {"profile_picture_url": "ftp://images.example/avatar.png"},
        )
        self.assertContains(
            invalid,
            "Csak HTTP- vagy HTTPS-kép-URL adható meg.",
            status_code=400,
        )

        saved = self.client.post(
            "/account/profile/picture/",
            {"profile_picture_url": "https://images.example/avatar.png"},
        )
        self.assertRedirects(saved, "/account/profile/", fetch_redirect_response=False)
        self.user.refresh_from_db()
        self.assertEqual(self.user.profile_picture, "https://images.example/avatar.png")

        cleared = self.client.post(
            "/account/profile/picture/", {"profile_picture_url": ""}
        )
        self.assertRedirects(cleared, "/account/profile/", fetch_redirect_response=False)
        self.user.refresh_from_db()
        self.assertEqual(self.user.profile_picture_url, "")
        self.assertIn("api.dicebear.com", self.user.profile_picture)

    def test_personal_data_cannot_be_changed_by_the_user(self):
        response = self.client.post(
            "/account/profile/",
            {"last_name": "Új", "first_name": "Név", "phone": "123", "email": "hacker@example.org"},
        )

        self.assertEqual(response.status_code, 405)
        self.user.refresh_from_db()
        self.assertEqual((self.user.last_name, self.user.first_name), ("Minta", "Anna"))
        self.assertEqual(self.user.email, "student@example.org")
    def test_password_change_keeps_session_and_requires_current_password(self):
        bad = self.client.post(
            "/security/",
            {
                "old_password": "wrong",
                "new_password1": "brand-new-pass-9!",
                "new_password2": "brand-new-pass-9!",
            },
        )
        self.assertEqual(bad.status_code, 200)
        self.user.refresh_from_db()
        self.assertTrue(self.user.check_password("old-password-123!x"))

        good = self.client.post(
            "/security/",
            {
                "old_password": "old-password-123!x",
                "new_password1": "brand-new-pass-9!",
                "new_password2": "brand-new-pass-9!",
            },
        )
        self.assertRedirects(good, "/security/", fetch_redirect_response=False)
        self.user.refresh_from_db()
        self.assertTrue(self.user.check_password("brand-new-pass-9!"))
        self.assertEqual(self.client.get("/security/").status_code, 200)

    def test_passkey_only_user_can_set_a_password_without_current_one(self):
        self.user.set_unusable_password()
        self.user.save()
        self.client.force_login(self.user)

        response = self.client.post(
            "/security/",
            {"new_password1": "brand-new-pass-9!", "new_password2": "brand-new-pass-9!"},
        )

        self.assertRedirects(response, "/security/", fetch_redirect_response=False)
        self.user.refresh_from_db()
        self.assertTrue(self.user.check_password("brand-new-pass-9!"))

    def test_password_reset_flow_by_email(self):
        self.client.logout()

        response = self.client.post("/password/reset/", {"email": "STUDENT@example.org"})
        self.assertRedirects(response, "/password/reset/sent/", fetch_redirect_response=False)
        self.assertEqual(len(mail.outbox), 1)
        html_body, mime_type = mail.outbox[0].alternatives[0]
        self.assertEqual(mime_type, "text/html")
        self.assertIn("Új jelszó beállítása", html_body)
        link = re.search(r"https?://[^/\s]+(/password/reset/\S+)", mail.outbox[0].body).group(1)

        # Django swaps the token for a session-bound URL on the first visit.
        first = self.client.get(link)
        confirm_url = first["Location"] if first.status_code == 302 else link
        self.assertEqual(self.client.get(confirm_url).status_code, 200)
        done = self.client.post(
            confirm_url,
            {"new_password1": "reset-pass-77!ab", "new_password2": "reset-pass-77!ab"},
        )
        self.assertRedirects(done, "/password/reset/complete/", fetch_redirect_response=False)
        self.user.refresh_from_db()
        self.assertTrue(self.user.check_password("reset-pass-77!ab"))

    def test_password_reset_does_not_reveal_unknown_accounts(self):
        self.client.logout()

        response = self.client.post("/password/reset/", {"email": "nobody@example.org"})

        self.assertRedirects(response, "/password/reset/sent/", fetch_redirect_response=False)
        self.assertEqual(len(mail.outbox), 0)

    def test_password_reset_works_for_accounts_without_a_password(self):
        self.client.logout()
        self.user.set_unusable_password()
        self.user.save()

        self.client.post("/password/reset/", {"email": self.user.email})

        self.assertEqual(len(mail.outbox), 1)

    def test_registering_an_application_shows_the_secret_once(self):
        response = self._app_post()
        application = Application.objects.get(name="Új app")
        self.assertEqual(response.status_code, 200)

        secret = response.context["new_secret"]
        self.assertTrue(secret)
        self.assertContains(response, secret)
        application.refresh_from_db()
        self.assertNotEqual(application.client_secret, secret)
        self.assertTrue(application.client_secret.startswith("pbkdf2_"))
        self.assertEqual(application.user, self.user)
        self.assertEqual(application.authorization_grant_type, Application.GRANT_AUTHORIZATION_CODE)
        self.assertEqual(application.algorithm, Application.RS256_ALGORITHM)
        self.assertFalse(application.skip_authorization)
        self.assertEqual(application.profile.developer, "Fejlesztő Feri")
        self.assertFalse(application.profile.verified)

        again = self.client.get(f"/apps/{application.pk}/")
        self.assertNotContains(again, secret)

    def test_application_can_be_edited(self):
        application = self._create_application(self.user)

        edit_page = self.client.get(f"/apps/{application.pk}/edit/")

        self.assertEqual(edit_page.status_code, 200)
        response = self.client.post(
            f"/apps/{application.pk}/edit/",
            {
                "name": "Módosított app",
                "short_description": "Módosított leírás",
                "developer": "Módosított fejlesztő",
                "client_type": Application.CLIENT_PUBLIC,
                "redirect_uris": "https://client.example/updated-callback",
            },
        )

        self.assertRedirects(
            response, f"/apps/{application.pk}/", fetch_redirect_response=False
        )
        application.refresh_from_db()
        self.assertEqual(application.name, "Módosított app")
        self.assertEqual(application.client_type, Application.CLIENT_PUBLIC)
        self.assertEqual(application.redirect_uris, "https://client.example/updated-callback")
        self.assertEqual(application.profile.developer, "Módosított fejlesztő")
        self.assertEqual(application.profile.short_description, "Módosított leírás")

    def test_users_cannot_choose_protocol_settings(self):
        self._app_post(
            authorization_grant_type=Application.GRANT_PASSWORD,
            skip_authorization="on",
            algorithm="HS256",
        )

        application = Application.objects.get(name="Új app")
        self.assertEqual(application.authorization_grant_type, Application.GRANT_AUTHORIZATION_CODE)
        self.assertFalse(application.skip_authorization)
        self.assertEqual(application.algorithm, Application.RS256_ALGORITHM)

    def test_staff_registered_applications_start_unverified(self):
        self.user.is_staff = True
        self.user.save()

        self._app_post()

        self.assertFalse(Application.objects.get(name="Új app").profile.verified)

    def test_insecure_or_invalid_redirect_uris_are_rejected(self):
        production_like = {**settings.OAUTH2_PROVIDER, "ALLOWED_REDIRECT_URI_SCHEMES": ["https"]}
        with self.settings(OAUTH2_PROVIDER=production_like):
            for uri in ("http://evil.example/cb", "javascript:alert(1)", "not a uri"):
                response = self._app_post(redirect_uris=uri)
                self.assertEqual(response.status_code, 200, uri)
                self.assertFalse(Application.objects.filter(name="Új app").exists(), uri)

    def test_application_count_is_limited_for_regular_users(self):
        from .dashboard_views import MAX_APPLICATIONS_PER_USER

        for index in range(MAX_APPLICATIONS_PER_USER):
            self._create_application(self.user, name=f"App {index}")

        response = self._app_post()

        self.assertRedirects(response, "/apps/", fetch_redirect_response=False)
        self.assertFalse(Application.objects.filter(name="Új app").exists())

    def test_logo_upload_accepts_png_and_rejects_other_formats(self):
        good = self._app_post(logo=_png_upload())
        self.assertEqual(good.status_code, 200)
        application = Application.objects.get(name="Új app")
        self.assertTrue(application.profile.logo.name.startswith("app-logos/"))

        gif = self._app_post(name="Gif app", logo=_png_upload("logo.gif", fmt="GIF"))
        svg = self._app_post(
            name="Svg app",
            logo=SimpleUploadedFile(
                "logo.svg",
                b"<svg xmlns='http://www.w3.org/2000/svg'/>",
                content_type="image/svg+xml",
            ),
        )
        self.assertFalse(Application.objects.filter(name__in=["Gif app", "Svg app"]).exists())
        self.assertEqual((gif.status_code, svg.status_code), (200, 200))

    def test_users_cannot_access_other_peoples_applications(self):
        theirs = self._create_application(self.other)

        for method, url in (
            ("get", f"/apps/{theirs.pk}/"),
            ("get", f"/apps/{theirs.pk}/edit/"),
            ("post", f"/apps/{theirs.pk}/edit/"),
            ("post", f"/apps/{theirs.pk}/rotate-secret/"),
            ("post", f"/apps/{theirs.pk}/delete/"),
        ):
            self.assertEqual(getattr(self.client, method)(url).status_code, 404, url)
        self.assertTrue(Application.objects.filter(pk=theirs.pk).exists())

    def test_rotating_and_deleting_an_application(self):
        application = self._create_application(self.user)
        old_hash = Application.objects.get(pk=application.pk).client_secret

        rotated = self.client.post(f"/apps/{application.pk}/rotate-secret/")
        self.assertEqual(rotated.status_code, 200)
        self.assertTrue(rotated.context["new_secret"])
        self.assertNotEqual(Application.objects.get(pk=application.pk).client_secret, old_hash)

        deleted = self.client.post(f"/apps/{application.pk}/delete/")
        self.assertRedirects(deleted, "/apps/", fetch_redirect_response=False)
        self.assertFalse(Application.objects.filter(pk=application.pk).exists())

    def test_application_management_views_of_the_toolkit_are_not_exposed(self):
        for url in ("/o/applications/", "/o/applications/register/", "/o/authorized_tokens/"):
            self.assertEqual(self.client.get(url).status_code, 404, url)

    def _grant(self, user, application, scope="openid email"):
        token = AccessToken.objects.create(
            user=user,
            application=application,
            token=f"token-{user.pk}-{application.pk}",
            expires=timezone.now() + timedelta(hours=1),
            scope=scope,
        )
        RefreshToken.objects.create(
            user=user,
            application=application,
            token=f"refresh-{user.pk}-{application.pk}",
            access_token=token,
        )
        return token

    def test_grants_are_listed_and_can_be_revoked(self):
        application = self._create_application(self.other, name="Külső app")
        self._grant(self.user, application, "openid email groups")
        self._grant(self.other, application)

        page = self.client.get("/grants/")
        self.assertContains(page, "Külső app")
        self.assertContains(page, "E-mail-cím")
        self.assertContains(page, "Iskolai csoportok és szerepek")

        response = self.client.post(f"/grants/{application.pk}/revoke/")

        self.assertRedirects(response, "/grants/", fetch_redirect_response=False)
        self.assertFalse(AccessToken.objects.filter(user=self.user).exists())
        self.assertFalse(RefreshToken.objects.filter(user=self.user).exists())
        self.assertTrue(AccessToken.objects.filter(user=self.other).exists())
        self.assertEqual(self.client.get("/grants/").context["grants"], [])

    def test_consent_screen_warns_about_unverified_applications(self):
        application = self._create_application(self.other, client_type=Application.CLIENT_PUBLIC)
        query = urlencode(
            {
                "response_type": "code",
                "client_id": application.client_id,
                "redirect_uri": "https://client.example/callback",
                "scope": "openid",
                "state": "s",
                "code_challenge": "c" * 43,
                "code_challenge_method": "S256",
            }
        )

        unverified = self.client.get(f"/o/authorize/?{query}")
        self.assertContains(unverified, "nem ellenőrizte az iskola")

        ApplicationProfile.objects.create(
            application=application, developer="X", short_description="Y", verified=True
        )
        verified = self.client.get(f"/o/authorize/?{query}")
        self.assertNotContains(verified, "nem ellenőrizte az iskola")
        self.assertContains(verified, "ellenőrzött alkalmazás")


@override_settings(
    SECURE_SSL_REDIRECT=False,
    SESSION_COOKIE_SECURE=False,
    CSRF_COOKIE_SECURE=False,
)
class ManualGroupAdminTests(TestCase):
    def setUp(self):
        config = GlobalConfig.get_solo()
        config.school_domain = "@example.org"
        config.save()
        self.admin = CustomUser.objects.create_superuser(
            email="admin@example.org", password="admin-password-123!x"
        )
        self.client.force_login(self.admin)

    def test_changelist_shows_calculated_smart_groups_read_only(self):
        student = CustomUser.objects.create_user(email="student@example.org")
        StudentProfile.objects.create(user=student)

        response = self.client.get("/admin/api/manualgroup/")

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "SmartGroupok")
        self.assertContains(response, "csak olvasható")
        self.assertContains(response, "smart-student")
        student_group = next(
            group
            for group in response.context["smart_groups"]
            if group["key"] == "smart-student"
        )
        self.assertEqual(student_group["member_count"], 1)

    def test_bulk_actions_change_public_flag(self):
        group = ManualGroup.objects.create(name="Stúdiósok", slug="studiosok")

        public_response = self.client.post(
            "/admin/api/manualgroup/",
            {
                "action": "make_selected_groups_public",
                "_selected_action": [str(group.pk)],
            },
        )
        self.assertEqual(public_response.status_code, 302)
        group.refresh_from_db()
        self.assertTrue(group.is_public)

        private_response = self.client.post(
            "/admin/api/manualgroup/",
            {
                "action": "make_selected_groups_private",
                "_selected_action": [str(group.pk)],
            },
        )
        self.assertEqual(private_response.status_code, 302)
        group.refresh_from_db()
        self.assertFalse(group.is_public)

    def test_bulk_move_preserves_selected_subtree(self):
        destination = ManualGroup.objects.create(name="Szakkörök", slug="szakkorok")
        source = ManualGroup.objects.create(name="Stúdiósok", slug="studiosok")
        child = ManualGroup.objects.create(
            name="Betanulók", slug="betanulok", parent=source
        )

        action_response = self.client.post(
            "/admin/api/manualgroup/",
            {
                "action": "move_selected_groups_under_parent",
                "_selected_action": [str(source.pk), str(child.pk)],
            },
        )
        self.assertEqual(action_response.status_code, 200)
        self.assertContains(action_response, "Új szülőcsoport")

        move_response = self.client.post(
            "/admin/api/manualgroup/bulk-move/",
            {
                "_selected_action": [str(source.pk), str(child.pk)],
                "parent": str(destination.pk),
            },
        )
        self.assertEqual(move_response.status_code, 302)
        source.refresh_from_db()
        child.refresh_from_db()
        self.assertEqual(source.parent, destination)
        self.assertEqual(child.parent, source)

        cycle_response = self.client.post(
            "/admin/api/manualgroup/bulk-move/",
            {
                "_selected_action": [str(source.pk)],
                "parent": str(child.pk),
            },
        )
        self.assertEqual(cycle_response.status_code, 200)
        self.assertIn("parent", cycle_response.context["form"].errors)
        source.refresh_from_db()
        self.assertEqual(source.parent, destination)


@override_settings(
    SECURE_SSL_REDIRECT=False,
    SESSION_COOKIE_SECURE=False,
    CSRF_COOKIE_SECURE=False,
)
class GlobalConfigTests(TestCase):
    def setUp(self):
        self.admin = CustomUser.objects.create_superuser(
            email="admin@example.org", password="admin-password-123!x"
        )
        self.client.force_login(self.admin)

    def test_migration_creates_the_single_record(self):
        self.assertEqual(GlobalConfig.objects.count(), 1)
        self.assertEqual(GlobalConfig.get_solo().pk, 1)
        self.assertEqual(
            GlobalConfig.get_solo().passkey_prompt_frequency,
            GlobalConfig.LoginPromptFrequency.RECOMMENDED,
        )
        self.assertEqual(
            GlobalConfig.get_solo().student_profile_prompt_frequency,
            GlobalConfig.LoginPromptFrequency.RECOMMENDED,
        )
        self.assertEqual(
            GlobalConfig.get_solo().grant_preference_prompt_frequency,
            GlobalConfig.GrantPreferenceFrequency.NEVER,
        )
        self.assertEqual(GlobalConfig.get_solo().browser_account_token_lifetime_days, 7)
        self.assertEqual(GlobalConfig.get_solo().account_chooser_lifetime_days, 90)
        self.assertEqual(GlobalConfig.get_solo().max_remembered_accounts, 5)
        self.assertEqual(GlobalConfig.get_solo().oidc_access_token_lifetime_seconds, 3600)
        self.assertEqual(GlobalConfig.get_solo().oidc_id_token_lifetime_seconds, 3600)

    def test_email_classification_uses_configured_school_domain(self):
        config = GlobalConfig.get_solo()
        config.school_domain = "@example.org"
        config.save()

        self.assertTrue(email_info("student@example.org").is_in_school_domain)
        self.assertFalse(email_info("student@szlgbp.hu").is_in_school_domain)

    def test_authentication_token_lifetimes_are_bounded(self):
        config = GlobalConfig.get_solo()
        for field, invalid_value in (
            ("browser_account_token_lifetime_days", 31),
            ("account_chooser_lifetime_days", 366),
            ("max_remembered_accounts", 11),
            ("oidc_access_token_lifetime_seconds", 59),
            ("oidc_id_token_lifetime_seconds", 86401),
        ):
            with self.subTest(field=field):
                original = getattr(config, field)
                setattr(config, field, invalid_value)
                with self.assertRaises(ValidationError):
                    config.full_clean()
                setattr(config, field, original)

    def test_only_one_record_can_exist_and_it_cannot_be_deleted(self):
        with self.assertRaises(IntegrityError), transaction.atomic():
            GlobalConfig.objects.create(
                passkey_prompt_frequency=GlobalConfig.LoginPromptFrequency.NEVER
            )

        # Saving a new instance updates the single row instead of adding another.
        GlobalConfig(
            passkey_prompt_frequency=GlobalConfig.LoginPromptFrequency.NEVER
        ).save()

        self.assertEqual(GlobalConfig.objects.count(), 1)
        self.assertEqual(
            GlobalConfig.get_solo().passkey_prompt_frequency,
            GlobalConfig.LoginPromptFrequency.NEVER,
        )

        GlobalConfig.get_solo().delete()
        self.assertEqual(GlobalConfig.objects.count(), 1)

    def test_admin_edits_the_record_but_cannot_add_or_delete(self):
        form = self.client.get("/admin/api/globalconfig/", follow=True)
        self.assertEqual(form.status_code, 200)
        self.assertContains(form, "passkey_prompt_frequency")
        self.assertContains(form, "student_profile_prompt_frequency")
        self.assertContains(form, "grant_preference_prompt_frequency")
        self.assertContains(form, "browser_account_token_lifetime_days")
        self.assertContains(form, "oidc_access_token_lifetime_seconds")
        self.assertContains(form, "oidc_id_token_lifetime_seconds")

        self.assertEqual(self.client.get("/admin/api/globalconfig/add/").status_code, 403)
        self.assertEqual(self.client.post("/admin/api/globalconfig/1/delete/").status_code, 403)

        self.client.post(
            "/admin/api/globalconfig/1/change/",
            {
                "_save": "Mentés",
                "student_profile_prompt_frequency": "recommended",
                "student_profile_prompt_every_n_logins": "10",
                "student_profile_prompt_interval_days": "30",
                "passkey_prompt_frequency": "never",
                "passkey_prompt_every_n_logins": "10",
                "passkey_prompt_interval_days": "30",
                "grant_preference_prompt_frequency": "never",
                "grant_preference_prompt_every_n_grants": "5",
                "grant_preference_prompt_interval_days": "180",
                "browser_account_token_lifetime_days": "3",
                "account_chooser_lifetime_days": "120",
                "max_remembered_accounts": "7",
                "oidc_access_token_lifetime_seconds": "7200",
                "oidc_id_token_lifetime_seconds": "1800",
                "school_domain": "@szlgbp.hu",
                "terms_of_service_url": "",
            },
        )
        self.assertEqual(
            GlobalConfig.get_solo().passkey_prompt_frequency,
            GlobalConfig.LoginPromptFrequency.NEVER,
        )
        self.assertEqual(GlobalConfig.get_solo().browser_account_token_lifetime_days, 3)
        self.assertEqual(GlobalConfig.get_solo().account_chooser_lifetime_days, 120)
        self.assertEqual(GlobalConfig.get_solo().max_remembered_accounts, 7)
        self.assertEqual(GlobalConfig.get_solo().oidc_access_token_lifetime_seconds, 7200)
        self.assertEqual(GlobalConfig.get_solo().oidc_id_token_lifetime_seconds, 1800)
        self.assertEqual(GlobalConfig.objects.count(), 1)

    def test_admin_can_select_public_szlg_contacts(self):
        contact = CustomUser.objects.create_user(
            email="contact@example.org", first_name="Kapcsolat"
        )

        response = self.client.post(
            "/admin/api/globalconfig/1/change/",
            {
                "_save": "Mentés",
                "student_profile_prompt_frequency": "recommended",
                "student_profile_prompt_every_n_logins": "10",
                "student_profile_prompt_interval_days": "30",
                "passkey_prompt_frequency": "recommended",
                "passkey_prompt_every_n_logins": "10",
                "passkey_prompt_interval_days": "30",
                "grant_preference_prompt_frequency": "never",
                "grant_preference_prompt_every_n_grants": "5",
                "grant_preference_prompt_interval_days": "180",
                "browser_account_token_lifetime_days": "7",
                "account_chooser_lifetime_days": "90",
                "max_remembered_accounts": "5",
                "oidc_access_token_lifetime_seconds": "3600",
                "oidc_id_token_lifetime_seconds": "3600",
                "school_domain": "@szlgbp.hu",
                "terms_of_service_url": "",
                "administrator_contacts": [str(contact.pk)],
            },
        )

        self.assertEqual(response.status_code, 302)
        self.assertQuerySetEqual(
            GlobalConfig.get_solo().administrator_contacts.all(), [contact]
        )


@override_settings(
    SECURE_SSL_REDIRECT=False,
    SESSION_COOKIE_SECURE=False,
    CSRF_COOKIE_SECURE=False,
)
class PasskeyPromoTests(TestCase):
    PASSWORD = "promo-password-123!x"

    def setUp(self):
        cache.clear()  # the login rate limit is keyed by e-mail and shared across tests
        self.user = CustomUser.objects.create_user(
            email="student@example.org", password=self.PASSWORD
        )

    def _password_login(self, next_url=""):
        return self.client.post(
            "/login/password/",
            {"email": self.user.email, "password": self.PASSWORD, "next": next_url},
        )

    def test_password_login_offers_a_passkey_and_later_continues_to_the_destination(self):
        response = self._password_login("/apps/")

        self.assertRedirects(response, "/login/passkey/offer/", fetch_redirect_response=False)
        offer = self.client.get("/login/passkey/offer/")
        self.assertContains(offer, "Jelkulcs beállítása")
        self.assertContains(offer, "Majd legközelebb")
        self.assertNotContains(offer, 'id="passkey-name"')

        later = self.client.post("/login/passkey/offer/")
        self.assertRedirects(later, "/apps/", fetch_redirect_response=False)
        self.assertRedirects(
            self.client.get("/login/passkey/offer/"), "/dashboard/", fetch_redirect_response=False
        )

    def test_recommended_offer_waits_before_showing_again(self):
        self._password_login()
        self.client.post("/login/passkey/offer/")
        self.client.post("/logout/")

        self.assertRedirects(self._password_login(), "/dashboard/", fetch_redirect_response=False)

    def test_admin_can_configure_offer_on_every_eligible_login(self):
        config = GlobalConfig.get_solo()
        config.passkey_prompt_frequency = GlobalConfig.LoginPromptFrequency.EVERY_LOGIN
        config.save()

        self._password_login()
        self.client.post("/login/passkey/offer/")
        self.client.post("/logout/")

        self.assertRedirects(
            self._password_login(),
            "/login/passkey/offer/",
            fetch_redirect_response=False,
        )

    def test_external_destination_is_never_followed(self):
        self._password_login("https://attacker.invalid/")

        later = self.client.post("/login/passkey/offer/")

        self.assertRedirects(later, "/dashboard/", fetch_redirect_response=False)

    def test_no_offer_when_disabled_in_the_global_config(self):
        config = GlobalConfig.get_solo()
        config.passkey_prompt_frequency = GlobalConfig.LoginPromptFrequency.NEVER
        config.save()

        self.assertRedirects(self._password_login(), "/dashboard/", fetch_redirect_response=False)

    def _add_passkey(self, user, tag=b"k"):
        return Passkey.objects.create(user=user, credential_id=b"cred-" + tag, public_key=b"key")

    def _remember_this_device(self):
        self._password_login()
        return self.client.post("/login/passkey/offer/", {"device_ready": "1"})

    def test_first_offer_is_the_full_pitch_without_a_device_shortcut(self):
        self._password_login()

        offer = self.client.get("/login/passkey/offer/")

        self.assertContains(offer, "Lépj be gyorsabban")
        self.assertContains(offer, "Adathalászat ellen is véd")
        self.assertNotContains(offer, "Ezen az eszközön már van jelkulcsom")

    def test_users_with_passkeys_are_offered_one_for_a_new_device(self):
        self._add_passkey(self.user)

        response = self._password_login("/apps/")

        self.assertRedirects(response, "/login/passkey/offer/", fetch_redirect_response=False)
        offer = self.client.get("/login/passkey/offer/")
        self.assertContains(offer, "Jelkulcs létrehozása ezen az eszközön")
        self.assertContains(offer, "Ezen az eszközön már van jelkulcsom")
        self.assertNotContains(offer, "Adathalászat ellen is véd")
        self.assertRedirects(
            self.client.post("/login/passkey/offer/"), "/apps/", fetch_redirect_response=False
        )

    def test_declaring_the_device_ready_stops_the_offer_on_this_device(self):
        self._add_passkey(self.user)

        response = self._remember_this_device()

        self.assertRedirects(response, "/dashboard/", fetch_redirect_response=False)
        self.assertIn("szlg_jelkulcs", self.client.cookies)
        self.client.post("/logout/")
        self.assertRedirects(self._password_login(), "/dashboard/", fetch_redirect_response=False)

    def test_device_memory_is_per_user(self):
        other = CustomUser.objects.create_user(email="other@example.org", password=self.PASSWORD)
        self._add_passkey(self.user, b"a")
        self._add_passkey(other, b"b")
        self._remember_this_device()
        self.client.post("/logout/")

        response = self.client.post(
            "/login/password/", {"email": other.email, "password": self.PASSWORD}
        )

        self.assertRedirects(response, "/login/passkey/offer/", fetch_redirect_response=False)

    def test_passkey_prompt_frequency_is_per_browser(self):
        self._add_passkey(self.user)
        self.client.cookies["szlg_cookie_consent"] = quote(
            json.dumps(
                {"revision": 2, "categories": ["necessary", "convenience"]}
            )
        )
        self._password_login()
        self.client.post("/login/passkey/offer/")
        self.client.post("/logout/")

        self.client.cookies.pop("szlg_jelkulcs", None)
        self.client.cookies.pop("szlg_prompt_device", None)

        self.assertRedirects(
            self._password_login(),
            "/login/passkey/offer/",
            fetch_redirect_response=False,
        )

    def test_tampered_device_cookie_is_ignored(self):
        self._add_passkey(self.user)
        self.client.cookies["szlg_jelkulcs"] = str(self.user.pk)

        self.assertRedirects(
            self._password_login(), "/login/passkey/offer/", fetch_redirect_response=False
        )

    def test_successful_passkey_login_marks_the_device(self):
        self._add_passkey(self.user)
        with patch("api.web_views.verify_authentication", return_value=self.user):
            self.client.post(
                "/login/passkey/verify/",
                data=json.dumps({"challenge_id": "c", "credential": {}}),
                content_type="application/json",
            )
        self.assertIn("szlg_jelkulcs", self.client.cookies)
        self.client.post("/logout/")

        self.assertRedirects(self._password_login(), "/dashboard/", fetch_redirect_response=False)

    def test_registering_a_passkey_marks_the_device(self):
        self._password_login()
        with patch("api.web_views.verify_registration"):
            self.client.post(
                "/account/passkeys/register/verify/",
                data=json.dumps({"credential": {}, "name": "Chrome · Windows"}),
                content_type="application/json",
            )

        self.assertIn("szlg_jelkulcs", self.client.cookies)
    def test_passkey_login_never_triggers_the_offer(self):
        with patch("api.web_views.verify_authentication", return_value=self.user):
            response = self.client.post(
                "/login/passkey/verify/",
                data=json.dumps({"challenge_id": "c", "credential": {}, "next": ""}),
                content_type="application/json",
            )

        self.assertEqual(response.json()["redirect"], "/dashboard/")
        self.assertNotIn("passkey_promo_next", self.client.session)

    def test_offer_without_a_pending_password_login_goes_to_the_dashboard(self):
        self.client.force_login(self.user)

        self.assertRedirects(
            self.client.get("/login/passkey/offer/"), "/dashboard/", fetch_redirect_response=False
        )

    def test_offer_requires_login(self):
        self.assertEqual(self.client.get("/login/passkey/offer/").status_code, 302)
        self.assertIn("/login/", self.client.get("/login/passkey/offer/")["Location"])

    def test_registering_from_the_offer_returns_to_the_destination_without_a_name(self):
        self._password_login("/grants/")

        with patch("api.web_views.verify_registration") as register:
            response = self.client.post(
                "/account/passkeys/register/verify/",
                data=json.dumps({"credential": {}, "name": "Chrome · Windows", "promo": True}),
                content_type="application/json",
            )

        self.assertEqual(response.json(), {"redirect": "/grants/"})
        register.assert_called_once()
        self.assertEqual(register.call_args.args[2], "Chrome · Windows")
        self.assertNotIn("passkey_promo_next", self.client.session)

    def test_registering_from_the_security_page_stays_on_the_security_page(self):
        self._password_login("/grants/")

        with patch("api.web_views.verify_registration"):
            response = self.client.post(
                "/account/passkeys/register/verify/",
                data=json.dumps({"credential": {}, "name": "Saját eszköz"}),
                content_type="application/json",
            )

        self.assertEqual(response.json(), {"redirect": "/security/"})


@override_settings(
    SECURE_SSL_REDIRECT=False,
    SESSION_COOKIE_SECURE=False,
    CSRF_COOKIE_SECURE=False,
)
class ConsentRerenderTests(TestCase):
    """The approval page after a rejected POST must still show the application."""

    def setUp(self):
        self.user = CustomUser.objects.create_user(email="student@example.org", password="x-Pass-123456!")
        self.application = Application.objects.create(
            name="Igazoláskezelő",
            user=self.user,
            client_type=Application.CLIENT_CONFIDENTIAL,
            authorization_grant_type=Application.GRANT_AUTHORIZATION_CODE,
            redirect_uris="https://client.example/callback",
            algorithm=Application.RS256_ALGORITHM,
        )
        ApplicationProfile.objects.create(
            application=self.application,
            developer="Balla Botond",
            short_description="Az F-tagozat webappja",
            verified=True,
        )
        self.client.force_login(self.user)

    def test_rejected_approval_keeps_application_details_and_verified_state(self):
        with self.assertLogs("szlg_plusz.oidc_urls", level="WARNING") as logs:
            response = self.client.post(
                "/o/authorize/",
                {"allow": "true", "client_id": self.application.client_id, "scope": "openid email"},
            )

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Igazoláskezelő")
        self.assertContains(response, "Balla Botond")
        self.assertContains(response, "Az F-tagozat webappja")
        self.assertContains(response, "ellenőrzött alkalmazás")
        self.assertNotContains(response, "nem ellenőrizte az iskola")
        self.assertContains(response, "A jóváhagyási kérés adatai nem voltak érvényesek.")
        self.assertContains(response, "E-mail-cím")
        self.assertIn("redirect_uri", logs.output[0])
        self.assertNotIn(self.application.client_id, logs.output[0])

    def test_unknown_client_shows_no_verification_notice(self):
        response = self.client.post("/o/authorize/", {"allow": "true", "client_id": "does-not-exist"})

        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, "nem ellenőrizte az iskola")
        self.assertNotContains(response, "ellenőrzött alkalmazás")


@override_settings(
    SECURE_SSL_REDIRECT=False,
    SESSION_COOKIE_SECURE=False,
    CSRF_COOKIE_SECURE=False,
)
class CsrfFailurePageTests(TestCase):
    def test_initial_login_page_issues_csrf_cookie_for_passkey_login(self):
        cache.clear()
        client = Client(enforce_csrf_checks=True)

        login_page = client.get("/login/")
        self.assertEqual(login_page.status_code, 200)
        csrf_cookie = client.cookies.get(settings.CSRF_COOKIE_NAME)
        self.assertIsNotNone(csrf_cookie)

        response = client.post(
            "/login/passkey/options/",
            data=json.dumps({"email": ""}),
            content_type="application/json",
            HTTP_X_CSRFTOKEN=csrf_cookie.value,
        )

        self.assertEqual(response.status_code, 200)
        self.assertIn("challenge_id", response.json())

    def test_failed_csrf_check_shows_a_readable_page_with_the_reason(self):
        client = Client(enforce_csrf_checks=True)

        with self.assertLogs("api.web_views", level="WARNING"):
            response = client.post("/login/password/", {"email": "a@example.org", "password": "x"})

        self.assertEqual(response.status_code, 403)
        self.assertContains(response, "A kérés nem teljesíthető", status_code=403)
        self.assertContains(response, "CSRF", status_code=403)


@override_settings(SECURE_SSL_REDIRECT=False)
class OidcIssuerTests(TestCase):
    def test_discovery_advertises_the_configured_https_issuer_even_over_http(self):
        provider = {**settings.OAUTH2_PROVIDER, "OIDC_ISS_ENDPOINT": "https://sso.example.test/o"}

        with self.settings(OAUTH2_PROVIDER=provider):
            document = self.client.get("/o/.well-known/openid-configuration").json()

        self.assertEqual(document["issuer"], "https://sso.example.test/o")
        for key in ("authorization_endpoint", "token_endpoint", "userinfo_endpoint", "jwks_uri"):
            self.assertTrue(document[key].startswith("https://sso.example.test/o/"), key)

    def test_debug_with_a_public_host_raises_a_warning(self):
        from .checks import debug_on_public_host

        with self.settings(DEBUG=True, ALLOWED_HOSTS=["sso.szlg.info"]):
            warnings = debug_on_public_host(None)
        self.assertEqual([warning.id for warning in warnings], ["szlgplus.W001"])

        for debug, hosts in ((False, ["sso.szlg.info"]), (True, ["localhost", "127.0.0.1", "0.0.0.0"])):
            with self.settings(DEBUG=debug, ALLOWED_HOSTS=hosts):
                self.assertEqual(debug_on_public_host(None), [])


@override_settings(
    SECURE_SSL_REDIRECT=False,
    SESSION_COOKIE_SECURE=False,
    CSRF_COOKIE_SECURE=False,
)
class ConsentErrorPageTests(TestCase):
    """Invalid authorization requests must explain themselves instead of looking like a consent page."""

    def setUp(self):
        self.user = CustomUser.objects.create_user(email="student@example.org", password="x-Pass-123456!")
        self.application = Application.objects.create(
            name="Igazoláskezelő",
            user=self.user,
            client_type=Application.CLIENT_CONFIDENTIAL,
            authorization_grant_type=Application.GRANT_AUTHORIZATION_CODE,
            redirect_uris="https://ikapi.example/api/auth/sso/callback",
            algorithm=Application.RS256_ALGORITHM,
        )
        self.client.force_login(self.user)

    def _authorize(self, **overrides):
        params = {
            "response_type": "code",
            "client_id": self.application.client_id,
            "redirect_uri": "https://ikapi.example/api/auth/sso/callback",
            "scope": "openid profile",
            "state": "s",
            "nonce": "n",
            "code_challenge": "c" * 43,
            "code_challenge_method": "S256",
        }
        params.update(overrides)
        return self.client.get("/o/authorize/?" + urlencode(params))

    def test_mismatching_redirect_uri_is_explained_and_logged(self):
        wrong = "https://sso.example/api/auth/sso/callback"

        with self.assertLogs("szlg_plusz.oidc_urls", level="WARNING") as logs:
            response = self._authorize(redirect_uri=wrong)

        self.assertEqual(response.status_code, 400)
        self.assertContains(response, "nem egyezik az alkalmazás regisztrált URI", status_code=400)
        self.assertContains(response, "Mismatching redirect URI.", status_code=400)
        self.assertContains(response, wrong, status_code=400)
        self.assertNotContains(response, "Engedélyezés", status_code=400)
        self.assertNotContains(response, "Alapvető bejelentkezés", status_code=400)
        self.assertIn(wrong, logs.output[0])

    def test_unknown_client_is_explained(self):
        response = self._authorize(client_id="does-not-exist")

        self.assertEqual(response.status_code, 400)
        self.assertContains(response, "Ismeretlen alkalmazás", status_code=400)
        self.assertNotContains(response, "Engedélyezés", status_code=400)

    def test_a_valid_request_still_shows_the_consent_page(self):
        response = self._authorize()

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Engedélyezés")
        self.assertNotContains(response, "Hibakód")


@override_settings(
    SECURE_SSL_REDIRECT=False,
    SESSION_COOKIE_SECURE=False,
    CSRF_COOKIE_SECURE=False,
)
class AccountChooserTests(TestCase):
    PASSWORD = "chooser-password-123!x"

    def setUp(self):
        cache.clear()
        config = GlobalConfig.get_solo()
        config.passkey_prompt_frequency = GlobalConfig.LoginPromptFrequency.NEVER
        config.save()
        self.first = CustomUser.objects.create_user(
            email="first@example.org",
            password=self.PASSWORD,
            first_name="Anna",
            last_name="Minta",
        )
        self.second = CustomUser.objects.create_user(
            email="second@example.org",
            password=self.PASSWORD,
            first_name="Béla",
            last_name="Példa",
        )

    def _password_login(self, email, **extra):
        return self.client.post(
            "/login/password/",
            {"email": email, "password": self.PASSWORD, **extra},
        )

    def test_signed_account_cookie_survives_logout_and_populates_chooser(self):
        self.assertRedirects(
            self._password_login(self.first.email), "/dashboard/", fetch_redirect_response=False
        )
        self.client.post("/logout/")

        self.assertIn("szlg_accounts", self.client.cookies)
        chooser = self.client.get("/login/")

        self.assertContains(chooser, "Fiókválasztó")
        self.assertContains(chooser, self.first.email)
        self.assertContains(chooser, "Minta Anna")
        self.assertNotContains(chooser, 'id="email"')

    def test_account_chooser_and_selected_account_display_profile_picture(self):
        self.first.profile_picture_allowed = True
        self.first.profile_picture_url = "https://images.example/account.png"
        self.first.save(update_fields=["profile_picture_allowed", "profile_picture_url"])
        self._password_login(self.first.email)
        self.client.post("/logout/")

        chooser = self.client.get("/login/")
        selected = self.client.get(f"/login/?account={self.first.pk}")

        for response in (chooser, selected):
            with self.subTest(status=response.status_code):
                self.assertContains(response, 'src="https://images.example/account.png"')
                self.assertContains(response, "data-avatar-image")
                self.assertContains(response, "avatar-initials")

    def test_oauth_account_chooser_identifies_the_requested_application(self):
        application = Application.objects.create(
            name="Canva",
            user=self.first,
            client_type=Application.CLIENT_PUBLIC,
            authorization_grant_type=Application.GRANT_AUTHORIZATION_CODE,
            redirect_uris="https://client.example/callback",
            algorithm=Application.RS256_ALGORITHM,
        )
        ApplicationProfile.objects.create(
            application=application,
            developer="Canva fejlesztő",
            short_description="Kreatív tervezőalkalmazás",
        )
        self._password_login(self.first.email)
        self.client.post("/logout/")
        next_url = "/o/authorize/?" + urlencode({"client_id": application.client_id})

        chooser = self.client.get("/login/", {"next": next_url})

        self.assertContains(chooser, "Tovább ide:")
        self.assertContains(chooser, "Canva")
        self.assertContains(chooser, "Kreatív tervezőalkalmazás")
        self.assertContains(chooser, "Fejlesztő: Canva fejlesztő")

    def test_selected_account_skips_identifier_and_is_bound_to_cookie_identity(self):
        self._password_login(self.first.email)
        self.client.post("/logout/")
        selected = self.client.get(f"/login/?account={self.first.pk}")
        self.assertContains(selected, 'name="account_id"')
        self.assertNotContains(selected, 'id="email"')

        response = self.client.post(
            "/login/password/",
            {
                "account_id": self.first.pk,
                "email": self.second.email,
                "password": self.PASSWORD,
            },
        )

        self.assertRedirects(response, "/dashboard/", fetch_redirect_response=False)
        self.assertEqual(str(self.client.session["_auth_user_id"]), str(self.first.pk))

    def test_adding_an_account_keeps_recent_accounts_and_tampering_is_ignored(self):
        self._password_login(self.first.email)
        self.client.post("/logout/")
        self.client.get("/login/?add_account=1")
        self._password_login(self.second.email, add_account="1")
        self.client.post("/logout/")

        chooser = self.client.get("/login/")
        self.assertContains(chooser, self.first.email)
        self.assertContains(chooser, self.second.email)

        self.client.cookies["szlg_accounts"] = str(self.first.pk)
        tampered = self.client.get("/login/")
        self.assertNotContains(tampered, "Fiókválasztó")
        self.assertContains(tampered, 'id="email"')

    def test_accounts_keep_independent_tokens_and_switch_without_a_password(self):
        self._password_login(self.first.email)
        self.first.refresh_from_db()
        first_authenticated_at = self.first.last_login
        first_cookie_name = f"szlg_login_{self.first.pk}"
        first_cookie = self.client.cookies[first_cookie_name]
        first_token = BrowserAccountToken.objects.get(user=self.first)

        self.assertTrue(first_cookie["httponly"])
        self.assertEqual(first_cookie["path"], "/login/")
        self.assertEqual(
            first_token.token_hash,
            hashlib.sha256(first_cookie.value.encode("ascii")).hexdigest(),
        )
        self.assertNotEqual(first_token.token_hash, first_cookie.value)
        self.assertAlmostEqual(
            (first_token.expires_at - timezone.now()).total_seconds(),
            7 * 24 * 60 * 60,
            delta=2,
        )

        add_account_page = self.client.post(
            "/login/switch/start/",
            {"add_account": "1", "next": "/dashboard/"},
        )
        self.assertEqual(add_account_page.status_code, 302)
        self.assertIn("add_account=1", add_account_page["Location"])

        self._password_login(self.second.email, add_account="1")
        second_cookie_name = f"szlg_login_{self.second.pk}"
        self.assertEqual(
            str(self.client.session["_auth_user_id"]), str(self.first.pk)
        )
        self.assertTrue(BrowserAccountToken.objects.filter(user=self.first).exists())
        self.assertTrue(BrowserAccountToken.objects.filter(user=self.second).exists())
        chooser = self.client.get("/login/?switch=1")
        self.assertContains(chooser, self.first.email)
        self.assertContains(chooser, self.second.email)
        self.assertContains(chooser, "Ezt a fiókot használod")
        self.assertContains(chooser, "Bejelentkezve")

        switched_to_second = self.client.post(
            "/login/switch/",
            {"account_id": self.second.pk, "next": "/dashboard/"},
        )
        self.assertRedirects(
            switched_to_second, "/dashboard/", fetch_redirect_response=False
        )
        self.assertEqual(
            str(self.client.session["_auth_user_id"]), str(self.second.pk)
        )
        self.first.refresh_from_db()
        self.assertEqual(self.first.last_login, first_authenticated_at)
        self.assertEqual(self.client.cookies[first_cookie_name].value, first_cookie.value)
        self.assertTrue(BrowserAccountToken.objects.filter(user=self.second).exists())

        switched_to_first = self.client.post(
            "/login/switch/",
            {"account_id": self.first.pk, "next": "/dashboard/"},
        )
        self.assertRedirects(
            switched_to_first, "/dashboard/", fetch_redirect_response=False
        )
        self.assertEqual(
            str(self.client.session["_auth_user_id"]), str(self.first.pk)
        )
        rotated_cookie = self.client.cookies[first_cookie_name].value
        self.assertNotEqual(rotated_cookie, first_cookie.value)
        first_token.refresh_from_db()
        self.assertEqual(
            first_token.token_hash,
            hashlib.sha256(rotated_cookie.encode("ascii")).hexdigest(),
        )
        self.assertIn(second_cookie_name, self.client.cookies)

    def test_adding_an_account_with_a_passkey_keeps_the_current_session(self):
        self._password_login(self.first.email)
        self.client.post(
            "/login/switch/start/",
            {"add_account": "1", "next": "/dashboard/"},
        )

        with patch("api.web_views.verify_authentication", return_value=self.second):
            response = self.client.post(
                "/login/passkey/verify/",
                data=json.dumps(
                    {
                        "challenge_id": "add-account-challenge",
                        "credential": {},
                        "add_account": True,
                        "next": "/dashboard/",
                    }
                ),
                content_type="application/json",
            )

        self.assertEqual(
            response.json(),
            {"redirect": "/login/?switch=1&next=%2Fdashboard%2F"},
        )
        self.assertEqual(
            str(self.client.session["_auth_user_id"]), str(self.first.pk)
        )
        self.assertTrue(BrowserAccountToken.objects.filter(user=self.first).exists())
        self.assertTrue(BrowserAccountToken.objects.filter(user=self.second).exists())
        chooser = self.client.get(response.json()["redirect"])
        self.assertContains(chooser, self.first.email)
        self.assertContains(chooser, self.second.email)

    def test_switch_start_preserves_an_existing_authenticated_session(self):
        self.client.force_login(self.first)

        response = self.client.post(
            "/login/switch/start/", {"next": "/security/"}
        )

        self.assertEqual(response.status_code, 302)
        self.assertIn("switch=1", response["Location"])
        self.assertTrue(BrowserAccountToken.objects.filter(user=self.first).exists())
        self.assertIn(f"szlg_login_{self.first.pk}", response.cookies)
        chooser = self.client.get(response["Location"])
        self.assertContains(chooser, "Ezt a fiókot használod")

    def test_expired_django_session_can_resume_from_a_valid_account_token(self):
        self._password_login(self.first.email)
        self.client.cookies.pop(settings.SESSION_COOKIE_NAME, None)

        response = self.client.post(
            "/login/switch/start/", {"next": "/dashboard/"}
        )
        self.assertEqual(response.status_code, 302)
        self.assertIn("switch=1", response["Location"])
        chooser = self.client.get(response["Location"])
        self.assertContains(chooser, "Bejelentkezve")

        switched = self.client.post(
            "/login/switch/",
            {"account_id": self.first.pk, "next": "/dashboard/"},
        )
        self.assertRedirects(switched, "/dashboard/", fetch_redirect_response=False)
        self.assertEqual(
            str(self.client.session["_auth_user_id"]), str(self.first.pk)
        )

    def test_browser_account_token_lifetime_uses_global_config(self):
        config = GlobalConfig.get_solo()
        config.browser_account_token_lifetime_days = 3
        config.save(update_fields=["browser_account_token_lifetime_days"])

        self._password_login(self.first.email)

        token = BrowserAccountToken.objects.get(user=self.first)
        self.assertAlmostEqual(
            (token.expires_at - timezone.now()).total_seconds(),
            3 * 24 * 60 * 60,
            delta=2,
        )

    def test_configured_account_limit_evicts_oldest_account_and_token(self):
        config = GlobalConfig.get_solo()
        config.max_remembered_accounts = 1
        config.save(update_fields=["max_remembered_accounts"])

        self._password_login(self.first.email)
        self._password_login(self.second.email, add_account="1")

        self.assertFalse(BrowserAccountToken.objects.filter(user=self.first).exists())
        chooser = self.client.get("/login/?switch=1")
        self.assertContains(chooser, self.first.email)
        self.assertContains(chooser, self.second.email)
        self.assertContains(chooser, "Ezt a fiókot használod")

    def test_expired_token_is_marked_logged_out_and_requires_password(self):
        self._password_login(self.first.email)
        self._password_login(self.second.email, add_account="1")
        self.client.post(
            "/login/switch/",
            {"account_id": self.second.pk, "next": "/dashboard/"},
        )
        token = BrowserAccountToken.objects.get(user=self.first)
        token.expires_at = timezone.now() - timedelta(seconds=1)
        token.save(update_fields=["expires_at"])

        chooser = self.client.get("/login/?switch=1")
        self.assertContains(chooser, self.first.email)
        self.assertContains(chooser, "<i>Kijelentkezve</i>", html=True)

        response = self.client.post(
            "/login/switch/",
            {"account_id": self.first.pk, "next": "/dashboard/"},
        )
        self.assertEqual(response.status_code, 302)
        password_page = self.client.get(response["Location"])
        self.assertContains(password_page, 'name="password"')
        self.assertContains(password_page, self.first.email)
        self.assertFalse(BrowserAccountToken.objects.filter(user=self.first).exists())
        self.assertEqual(
            str(self.client.session["_auth_user_id"]), str(self.second.pk)
        )

    def test_logout_revokes_only_the_current_account_token(self):
        self._password_login(self.first.email)
        self._password_login(self.second.email, add_account="1")
        self.client.post(
            "/login/switch/",
            {"account_id": self.second.pk, "next": "/dashboard/"},
        )
        self.assertTrue(BrowserAccountToken.objects.filter(user=self.first).exists())
        self.assertTrue(BrowserAccountToken.objects.filter(user=self.second).exists())

        self.client.post("/logout/")

        self.assertTrue(BrowserAccountToken.objects.filter(user=self.first).exists())
        self.assertFalse(BrowserAccountToken.objects.filter(user=self.second).exists())
        chooser = self.client.get("/login/")
        self.assertContains(chooser, self.first.email)
        self.assertContains(chooser, self.second.email)
        self.assertContains(chooser, "Bejelentkezve")
        self.assertContains(chooser, "<i>Kijelentkezve</i>", html=True)

    def test_selector_can_sign_out_one_noncurrent_account_only(self):
        self._password_login(self.first.email)
        self._password_login(self.second.email, add_account="1")

        response = self.client.post(
            "/login/accounts/logout/",
            {"account_id": self.second.pk, "next": "/dashboard/"},
        )

        self.assertEqual(response.status_code, 302)
        self.assertEqual(
            str(self.client.session["_auth_user_id"]), str(self.first.pk)
        )
        self.assertTrue(BrowserAccountToken.objects.filter(user=self.first).exists())
        self.assertFalse(BrowserAccountToken.objects.filter(user=self.second).exists())
        chooser = self.client.get(response["Location"])
        self.assertContains(chooser, self.second.email)
        self.assertContains(chooser, "<i>Kijelentkezve</i>", html=True)

    def test_selector_can_remove_an_account_from_memory(self):
        self._password_login(self.first.email)
        self._password_login(self.second.email, add_account="1")

        response = self.client.post(
            "/login/accounts/remove/",
            {"account_id": self.second.pk, "next": "/dashboard/"},
        )

        self.assertEqual(response.status_code, 302)
        self.assertEqual(
            str(self.client.session["_auth_user_id"]), str(self.first.pk)
        )
        self.assertTrue(BrowserAccountToken.objects.filter(user=self.first).exists())
        self.assertFalse(BrowserAccountToken.objects.filter(user=self.second).exists())
        chooser = self.client.get(response["Location"])
        self.assertContains(chooser, self.first.email)
        self.assertNotContains(chooser, self.second.email)

    def test_selector_can_sign_out_the_current_account_and_keep_it_listed(self):
        self._password_login(self.first.email)
        chooser = self.client.post(
            "/login/switch/start/", {"next": "/dashboard/"}
        )
        self.assertEqual(chooser.status_code, 302)
        selector = self.client.get(chooser["Location"])
        self.assertContains(selector, "Kijelentkezés ezen az eszközön")
        self.assertContains(selector, "Eltávolítás a memóriából")

        response = self.client.post(
            "/login/accounts/logout/",
            {"account_id": self.first.pk, "next": "/dashboard/"},
        )

        self.assertEqual(response.status_code, 302)
        self.assertNotIn("_auth_user_id", self.client.session)
        self.assertFalse(BrowserAccountToken.objects.filter(user=self.first).exists())
        signed_out_selector = self.client.get(response["Location"])
        self.assertContains(signed_out_selector, self.first.email)
        self.assertContains(signed_out_selector, "<i>Kijelentkezve</i>", html=True)

    def test_dashboard_header_uses_avatar_menu_for_switch_and_logout(self):
        self._password_login(self.first.email)

        dashboard = self.client.get("/dashboard/")

        self.assertContains(dashboard, 'class="user-menu"')
        self.assertContains(dashboard, 'class="user-menu-trigger"')
        self.assertContains(dashboard, "Fiókváltás / fiókok kezelése")
        self.assertContains(dashboard, "Másik fiók hozzáadása")
        self.assertContains(dashboard, "Kijelentkezés")

    def test_password_change_invalidates_the_remembered_browser_token(self):
        self._password_login(self.first.email)
        self.first.set_password("a-new-strong-password-123!")
        self.first.save(update_fields=["password"])

        chooser = self.client.get("/login/")

        self.assertContains(chooser, "<i>Kijelentkezve</i>", html=True)
        self.assertFalse(BrowserAccountToken.objects.filter(user=self.first).exists())

    def test_deactivation_revokes_tokens_even_if_the_account_is_reactivated(self):
        self._password_login(self.first.email)
        self.assertTrue(BrowserAccountToken.objects.filter(user=self.first).exists())

        self.first.is_active = False
        self.first.save(update_fields=["is_active"])
        self.assertFalse(BrowserAccountToken.objects.filter(user=self.first).exists())

        self.first.is_active = True
        self.first.save(update_fields=["is_active"])
        self.assertFalse(BrowserAccountToken.objects.filter(user=self.first).exists())


@override_settings(
    SECURE_SSL_REDIRECT=False,
    SESSION_COOKIE_SECURE=False,
    CSRF_COOKIE_SECURE=False,
)
class DurableOAuthGrantTests(TestCase):
    def setUp(self):
        self.user = CustomUser.objects.create_user(
            email="oauth-user@example.org", password="oauth-password-123!x"
        )
        self.application = Application.objects.create(
            name="Fiókportál",
            user=self.user,
            client_type=Application.CLIENT_PUBLIC,
            authorization_grant_type=Application.GRANT_AUTHORIZATION_CODE,
            redirect_uris="https://client.example/callback",
            algorithm=Application.RS256_ALGORITHM,
        )
        self.authorization = {
            "response_type": "code",
            "client_id": self.application.client_id,
            "redirect_uri": "https://client.example/callback",
            "scope": "openid profile email",
            "state": "chooser-test-state",
            "nonce": "chooser-test-nonce",
            "code_challenge": "c" * 43,
            "code_challenge_method": "S256",
        }
        self.client.force_login(self.user)

    def _authorization_url(self, **overrides):
        params = {**self.authorization, **overrides}
        return "/o/authorize/?" + urlencode(params)

    def _approve_first_grant(self, **extra_values):
        consent = self.client.get(self._authorization_url())
        self.assertEqual(consent.status_code, 200)
        parser = HiddenInputParser()
        parser.feed(consent.content.decode())
        return self.client.post(
            parser.form_action,
            {**parser.values, "allow": "true", **extra_values},
        )

    def test_approved_grant_is_persistent_and_returns_to_confirmation_not_consent(self):
        self.user.profile_picture_allowed = True
        self.user.profile_picture_url = "https://images.example/confirmed.png"
        self.user.save(update_fields=["profile_picture_allowed", "profile_picture_url"])
        approval = self._approve_first_grant()
        self.assertEqual(approval.status_code, 302)
        connection = UserAppConnection.objects.get(user=self.user, application=self.application)
        self.assertEqual(set(connection.scopes), {"openid", "profile", "email"})
        self.assertEqual(connection.interaction_mode, UserAppConnection.InteractionMode.INHERIT)

        confirmation = self.client.get(self._authorization_url(state="second-state"))
        self.assertEqual(confirmation.status_code, 200)
        self.assertContains(confirmation, "A következő applikációba tervezel újra bejelentkezni")
        self.assertContains(confirmation, "Fiókportál")
        self.assertContains(confirmation, 'src="https://images.example/confirmed.png"')
        self.assertNotContains(confirmation, "Hozzáférés engedélyezése")

        parser = HiddenInputParser()
        parser.feed(confirmation.content.decode())
        resumed = self.client.post(
            parser.form_action,
            {**parser.values, "state": "second-state", "allow": "true"},
        )
        self.assertEqual(resumed.status_code, 302)
        self.assertIn("code", parse_qs(urlparse(resumed["Location"]).query), resumed["Location"])
        replay = self.client.post(
            parser.form_action,
            {**parser.values, "state": "second-state", "allow": "true"},
        )
        self.assertEqual(replay.status_code, 400)

    def test_oauth_other_account_action_keeps_the_current_login(self):
        self._approve_first_grant()
        confirmation = self.client.get(self._authorization_url(state="switch-state"))
        self.assertEqual(confirmation.status_code, 200)
        self.assertContains(confirmation, 'action="/login/switch/start/"')
        self.assertNotContains(confirmation, 'action="/logout/"')

        response = self.client.post(
            "/login/switch/start/",
            {"next": confirmation.context["next_url"]},
        )

        self.assertEqual(response.status_code, 302)
        self.assertIn("switch=1", response["Location"])
        self.assertEqual(
            str(self.client.session["_auth_user_id"]), str(self.user.pk)
        )
        self.assertTrue(BrowserAccountToken.objects.filter(user=self.user).exists())

    def test_automatic_mode_skips_confirmation_but_new_scopes_need_consent(self):
        UserAppConnection.objects.create(
            user=self.user,
            application=self.application,
            scopes=["openid", "profile", "email"],
            interaction_mode=UserAppConnection.InteractionMode.AUTOMATIC,
        )

        automatic = self.client.get(self._authorization_url())
        self.assertEqual(automatic.status_code, 302)
        self.assertIn("code", parse_qs(urlparse(automatic["Location"]).query))

        expanded = self.client.get(self._authorization_url(scope="openid profile groups"))
        self.assertEqual(expanded.status_code, 200)
        self.assertContains(expanded, "Hozzáférés engedélyezése")

    def test_grant_checkbox_sets_an_app_override_and_same_scopes_need_no_new_grant(self):
        self.user.grant_interaction_default = "confirm"
        self.user.save(update_fields=["grant_interaction_default"])
        consent = self.client.get(self._authorization_url())
        self.assertContains(consent, 'name="grant_auto_login"')

        approval = self._approve_first_grant(grant_auto_login="1")

        self.assertEqual(approval.status_code, 302)
        connection = UserAppConnection.objects.get(
            user=self.user, application=self.application
        )
        self.assertEqual(
            connection.interaction_mode,
            UserAppConnection.InteractionMode.AUTOMATIC,
        )
        same_scopes = self.client.get(self._authorization_url())
        self.assertEqual(same_scopes.status_code, 302)
        self.assertNotEqual(same_scopes["Location"], self._authorization_url())

        additional_scope = self.client.get(
            self._authorization_url(scope="openid profile email groups")
        )
        self.assertEqual(additional_scope.status_code, 200)
        self.assertContains(additional_scope, "Hozzáférés engedélyezése")

    def test_user_default_is_inherited_and_app_mode_can_override_it(self):
        self.user.grant_interaction_default = UserAppConnection.InteractionMode.AUTOMATIC
        self.user.save(update_fields=["grant_interaction_default"])
        consent = self.client.get(self._authorization_url())
        self.assertNotContains(
            consent, 'name="grant_auto_login" value="1" checked'
        )
        self._approve_first_grant()
        connection = UserAppConnection.objects.get(
            user=self.user, application=self.application
        )

        self.assertEqual(
            connection.interaction_mode,
            UserAppConnection.InteractionMode.INHERIT,
        )
        inherited = self.client.get(self._authorization_url())
        self.assertEqual(inherited.status_code, 302)

        connection.interaction_mode = UserAppConnection.InteractionMode.CONFIRM
        connection.save(update_fields=["interaction_mode"])
        overridden = self.client.get(self._authorization_url())
        self.assertEqual(overridden.status_code, 200)
        self.assertContains(overridden, "A következő applikációba tervezel újra bejelentkezni")

    def test_grant_preference_is_reasked_at_the_configured_frequency(self):
        config = GlobalConfig.get_solo()
        config.grant_preference_prompt_frequency = (
            GlobalConfig.GrantPreferenceFrequency.EVERY_N_APP
        )
        config.grant_preference_prompt_every_n_grants = 1
        config.save()
        self._approve_first_grant(grant_auto_login="1")

        # One normal authorization is allowed; the next one asks again.
        self.assertEqual(self.client.get(self._authorization_url()).status_code, 302)
        declaration = self.client.get(self._authorization_url())
        self.assertEqual(declaration.status_code, 200)
        self.assertContains(declaration, 'name="grant_auto_login"')

        parser = HiddenInputParser()
        parser.feed(declaration.content.decode())
        response = self.client.post(
            parser.form_action,
            {**parser.values, "allow": "true"},
        )
        self.assertEqual(response.status_code, 302)
        connection = UserAppConnection.objects.get(
            user=self.user, application=self.application
        )
        self.assertEqual(
            connection.interaction_mode,
            UserAppConnection.InteractionMode.INHERIT,
        )

    def test_confirmation_can_return_interaction_required_without_ui_for_prompt_none(self):
        UserAppConnection.objects.create(
            user=self.user,
            application=self.application,
            scopes=["openid", "profile", "email"],
            interaction_mode=UserAppConnection.InteractionMode.CONFIRM,
        )

        response = self.client.get(self._authorization_url(prompt="none"))

        self.assertEqual(response.status_code, 302)
        query = parse_qs(urlparse(response["Location"]).query)
        self.assertEqual(query["error"], ["interaction_required"])
        self.assertEqual(query["state"], [self.authorization["state"]])

    def test_dashboard_can_change_and_revoke_a_durable_grant(self):
        connection = UserAppConnection.objects.create(
            user=self.user,
            application=self.application,
            scopes=["openid", "profile"],
        )

        updated = self.client.post(
            f"/grants/{self.application.pk}/interaction/",
            {"interaction_mode": UserAppConnection.InteractionMode.AUTOMATIC},
        )
        self.assertRedirects(updated, "/grants/", fetch_redirect_response=False)
        connection.refresh_from_db()
        self.assertEqual(
            connection.interaction_mode,
            UserAppConnection.InteractionMode.AUTOMATIC,
        )

        revoked = self.client.post(f"/grants/{self.application.pk}/revoke/")
        self.assertRedirects(revoked, "/grants/", fetch_redirect_response=False)
        self.assertFalse(
            UserAppConnection.objects.filter(
                user=self.user, application=self.application
            ).exists()
        )
