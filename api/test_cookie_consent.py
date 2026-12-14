import json
from urllib.parse import quote

from django.core.cache import cache
from django.test import TestCase, override_settings

from .cookie_consent import CONSENT_COOKIE_NAME, consented_categories
from .models import CustomUser, GlobalConfig


@override_settings(SECURE_SSL_REDIRECT=False)
class CookieConsentAssetTests(TestCase):
    def test_shared_consent_assets_are_available_on_public_and_login_pages(self):
        for path in ("/", "/login/"):
            with self.subTest(path=path):
                response = self.client.get(path)

                self.assertEqual(response.status_code, 200)
                self.assertContains(
                    response,
                    "/static/vendor/cookieconsent/3.3.0/cookieconsent.umd.js",
                )
                self.assertContains(response, "/static/js/szlg-consent.js")
                self.assertContains(response, "/static/js/sso-cookie-consent-config.js")
                self.assertContains(response, 'data-szlg-cookie-settings hidden')

    def test_szlg_plus_offers_optional_prompt_memory_but_no_unconfigured_analytics(self):
        response = self.client.get("/")

        self.assertNotContains(response, 'data-category="analytics"')
        self.assertNotContains(response, "static.cloudflareinsights.com/beacon.min.js")
        self.assertNotContains(response, "/_vercel/insights/script.js")
        self.assertContains(response, "/static/js/sso-cookie-consent-config.js")

    def test_cookie_consent_categories_are_decoded_and_require_current_revision(self):
        consent = quote(
            json.dumps(
                {"revision": 2, "categories": ["necessary", "convenience"]}
            )
        )

        self.assertEqual(
            consented_categories(consent), {"necessary", "convenience"}
        )
        self.assertEqual(
            consented_categories(
                quote(json.dumps({"revision": 1, "categories": ["convenience"]}))
            ),
            set(),
        )

    def test_http_only_prompt_cookie_is_removed_without_convenience_consent(self):
        self.client.cookies["szlg_prompt_device"] = "legacy-device-token"

        response = self.client.get("/login/")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.cookies["szlg_prompt_device"]["max-age"], 0)

    def test_http_only_prompt_cookie_is_kept_with_convenience_consent(self):
        self.client.cookies[CONSENT_COOKIE_NAME] = quote(
            json.dumps(
                {"revision": 2, "categories": ["necessary", "convenience"]}
            )
        )
        self.client.cookies["szlg_prompt_device"] = "consented-device-token"

        response = self.client.get("/login/")

        self.assertEqual(response.status_code, 200)
        self.assertNotIn("szlg_prompt_device", response.cookies)


@override_settings(
    SECURE_SSL_REDIRECT=False,
    SESSION_COOKIE_SECURE=False,
    CSRF_COOKIE_SECURE=False,
)
class PromptDeviceConsentTests(TestCase):
    PASSWORD = "prompt-consent-password-123!x"

    def setUp(self):
        cache.clear()
        self.user = CustomUser.objects.create_user(
            email="prompt-consent@example.org",
            password=self.PASSWORD,
        )
        config = GlobalConfig.get_solo()
        config.passkey_prompt_frequency = GlobalConfig.LoginPromptFrequency.EVERY_LOGIN
        config.student_profile_prompt_frequency = GlobalConfig.LoginPromptFrequency.NEVER
        config.save(
            update_fields=[
                "passkey_prompt_frequency",
                "student_profile_prompt_frequency",
            ]
        )

    def _login(self):
        return self.client.post(
            "/login/password/",
            {"email": self.user.email, "password": self.PASSWORD},
        )

    def test_login_does_not_create_prompt_device_cookie_without_convenience_consent(self):
        response = self._login()

        self.assertEqual(response.status_code, 302)
        self.assertEqual(response["Location"], "/login/passkey/offer/")
        self.assertNotIn("szlg_prompt_device", response.cookies)

    def test_login_remembers_prompt_frequency_after_convenience_consent(self):
        self.client.cookies[CONSENT_COOKIE_NAME] = quote(
            json.dumps(
                {"revision": 2, "categories": ["necessary", "convenience"]}
            )
        )

        response = self._login()

        self.assertEqual(response.status_code, 302)
        self.assertIn("szlg_prompt_device", response.cookies)
