import re
from html.parser import HTMLParser
from urllib.parse import parse_qs, urlencode, urlsplit
from unittest.mock import patch

from django.core import mail
from django.test import TestCase, override_settings
from django.urls import reverse
from oauth2_provider.models import Application

from .auth_continuation import AUTH_CONTINUATION_SESSION_KEY
from .models import ApplicationProfile, CustomUser, GlobalConfig
from .registration_views import _confirmation_token


class AnchorParser(HTMLParser):
    def __init__(self):
        super().__init__()
        self.hrefs = []

    def handle_starttag(self, tag, attrs):
        if tag == "a":
            self.hrefs.append(dict(attrs).get("href", ""))


@override_settings(
    SECURE_SSL_REDIRECT=False,
    SESSION_COOKIE_SECURE=False,
    CSRF_COOKIE_SECURE=False,
    EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend",
)
class AuthContinuationTests(TestCase):
    PASSWORD = "Violet-Train!Guitar-928"

    def setUp(self):
        config = GlobalConfig.get_solo()
        config.school_domain = "@example.org"
        config.passkey_prompt_frequency = GlobalConfig.LoginPromptFrequency.NEVER
        config.save()
        self.authorization_url = "/o/authorize/?" + urlencode(
            {
                "response_type": "code",
                "client_id": "example-client",
                "redirect_uri": "https://app.example/callback",
                "scope": "openid profile",
                "state": "client-state-value",
            }
        )

    @staticmethod
    def _href_for(response, path):
        parser = AnchorParser()
        parser.feed(response.content.decode())
        return next(
            href for href in parser.hrefs if urlsplit(href).path == path
        )

    @staticmethod
    def _next_from_href(href):
        return parse_qs(urlsplit(href).query).get("next", [None])[0]

    def test_anonymous_oidc_request_is_kept_as_the_login_next_url(self):
        owner = CustomUser.objects.create_user(
            email="owner@example.org", password=self.PASSWORD
        )
        application = Application.objects.create(
            name="Test client",
            user=owner,
            client_type=Application.CLIENT_PUBLIC,
            authorization_grant_type=Application.GRANT_AUTHORIZATION_CODE,
            redirect_uris="https://app.example/callback",
            algorithm=Application.RS256_ALGORITHM,
        )
        ApplicationProfile.objects.create(
            application=application,
            developer="Test developer",
            short_description="A test client",
        )
        authorization_url = "/o/authorize/?" + urlencode(
            {
                "response_type": "code",
                "client_id": application.client_id,
                "redirect_uri": "https://app.example/callback",
                "scope": "openid",
                "state": "client-state-value",
            }
        )

        response = self.client.get(authorization_url)

        self.assertEqual(response.status_code, 302)
        login_url = urlsplit(response["Location"])
        self.assertEqual(login_url.path, reverse("login"))
        self.assertEqual(
            parse_qs(login_url.query).get("next"), [authorization_url]
        )
        login_page = self.client.get(response["Location"])
        self.assertEqual(login_page.context["next_url"], authorization_url)

    def test_login_links_keep_next_for_signup_first_password_and_reset(self):
        login_page = self.client.get(
            reverse("login"), {"next": self.authorization_url}
        )

        self.assertEqual(login_page.context["next_url"], self.authorization_url)
        for route_name in ("register", "school-account-setup", "password-reset"):
            href = self._href_for(login_page, reverse(route_name))
            with self.subTest(route=route_name):
                self.assertEqual(self._next_from_href(href), self.authorization_url)
        self.assertEqual(
            self.client.session[AUTH_CONTINUATION_SESSION_KEY]["url"],
            self.authorization_url,
        )

    def test_signup_email_confirmation_and_password_login_resume_oidc(self):
        self.client.get(reverse("login"), {"next": self.authorization_url})
        register_href = self._href_for(
            self.client.get(
                reverse("login"), {"next": self.authorization_url}
            ),
            reverse("register"),
        )
        register_page = self.client.get(register_href)
        self.assertEqual(register_page.context["next_url"], self.authorization_url)

        with patch("api.registration_views._send_confirmation_email", return_value=True):
            sent = self.client.post(
                reverse("register"),
                {
                    "email": "new-user@example.com",
                    "first_name": "New",
                    "last_name": "User",
                    "password1": self.PASSWORD,
                    "password2": self.PASSWORD,
                    "privacy_consent": "on",
                    "next": self.authorization_url,
                },
            )

        self.assertEqual(sent.status_code, 200)
        self.assertEqual(sent.context["next_url"], self.authorization_url)
        self.assertEqual(len(mail.outbox), 0)
        user = CustomUser.objects.get(email="new-user@example.com")
        confirmation = self.client.post(
            reverse("email-confirm", args=[_confirmation_token(user)])
        )
        self.assertRedirects(
            confirmation,
            reverse("email-confirmed"),
            fetch_redirect_response=False,
        )

        confirmed = self.client.get(confirmation["Location"])
        login_href = self._href_for(confirmed, reverse("login"))
        self.assertEqual(self._next_from_href(login_href), self.authorization_url)
        login_page = self.client.get(login_href)
        self.assertEqual(login_page.context["next_url"], self.authorization_url)

        logged_in = self.client.post(
            reverse("password-login"),
            {
                "email": user.email,
                "password": self.PASSWORD,
                "next": login_page.context["next_url"],
            },
        )

        self.assertEqual(logged_in.status_code, 302)
        self.assertEqual(logged_in["Location"], self.authorization_url)
        self.assertNotIn(AUTH_CONTINUATION_SESSION_KEY, self.client.session)

    def test_first_password_setup_resumes_oidc_after_sign_in(self):
        user = CustomUser.objects.create_user(email="staff@example.org")
        self.client.get(reverse("login"), {"next": self.authorization_url})
        setup_href = self._href_for(
            self.client.get(
                reverse("login"), {"next": self.authorization_url}
            ),
            reverse("school-account-setup"),
        )
        setup_page = self.client.get(setup_href)
        self.assertEqual(setup_page.context["next_url"], self.authorization_url)

        start = self.client.post(
            reverse("school-account-setup"),
            {"email": user.email, "next": self.authorization_url},
        )
        self.assertRedirects(
            start,
            reverse("school-account-otp"),
            fetch_redirect_response=False,
        )
        code = re.search(r"(?<!\d)\d{6}(?!\d)", mail.outbox[0].body).group(0)
        verified = self.client.post(
            reverse("school-account-otp"),
            {"code": code, "next": self.authorization_url},
        )
        self.assertRedirects(
            verified,
            reverse("school-account-password"),
            fetch_redirect_response=False,
        )
        password_page = self.client.get(verified["Location"])
        self.assertEqual(password_page.context["next_url"], self.authorization_url)

        password_set = self.client.post(
            reverse("school-account-password"),
            {
                "new_password1": self.PASSWORD,
                "new_password2": self.PASSWORD,
                "next": self.authorization_url,
            },
        )
        self.assertRedirects(
            password_set,
            reverse("password-reset-complete"),
            fetch_redirect_response=False,
        )
        complete_page = self.client.get(password_set["Location"])
        login_href = self._href_for(complete_page, reverse("login"))
        self.assertEqual(self._next_from_href(login_href), self.authorization_url)

        login_page = self.client.get(login_href)
        logged_in = self.client.post(
            reverse("password-login"),
            {
                "email": user.email,
                "password": self.PASSWORD,
                "next": login_page.context["next_url"],
            },
        )

        self.assertEqual(logged_in.status_code, 302)
        self.assertEqual(logged_in["Location"], self.authorization_url)

    def test_password_reset_resumes_oidc_after_password_change(self):
        user = CustomUser.objects.create_user(
            email="reset-user@example.com",
            password="Original-Password!538",
        )
        self.client.get(reverse("login"), {"next": self.authorization_url})
        login_page = self.client.get(
            reverse("login"), {"next": self.authorization_url}
        )
        reset_href = self._href_for(login_page, reverse("password-reset"))
        reset_page = self.client.get(reset_href)
        self.assertEqual(reset_page.context["next_url"], self.authorization_url)

        sent = self.client.post(
            reverse("password-reset"),
            {"email": user.email, "next": self.authorization_url},
        )
        self.assertRedirects(
            sent,
            reverse("password-reset-done"),
            fetch_redirect_response=False,
        )
        done_page = self.client.get(sent["Location"])
        login_href = self._href_for(done_page, reverse("login"))
        self.assertEqual(self._next_from_href(login_href), self.authorization_url)

        email_links = AnchorParser()
        email_links.feed(mail.outbox[0].alternatives[0][0])
        reset_confirm_href = next(
            href
            for href in email_links.hrefs
            if urlsplit(href).path.count("/") >= 4
            and urlsplit(href).path.startswith("/password/reset/")
        )
        reset_confirm = self.client.get(reset_confirm_href, follow=True)
        self.assertEqual(reset_confirm.status_code, 200)
        self.assertEqual(reset_confirm.context["next_url"], self.authorization_url)
        reset_confirm_path = reset_confirm.request["PATH_INFO"]
        new_password = "Copper-River!Comet-702"
        changed = self.client.post(
            reset_confirm_path,
            {
                "new_password1": new_password,
                "new_password2": new_password,
                "next": self.authorization_url,
            },
        )
        self.assertRedirects(
            changed,
            reverse("password-reset-complete"),
            fetch_redirect_response=False,
        )
        complete_page = self.client.get(changed["Location"])
        complete_login_href = self._href_for(complete_page, reverse("login"))
        self.assertEqual(
            self._next_from_href(complete_login_href), self.authorization_url
        )

        login_page = self.client.get(complete_login_href)
        logged_in = self.client.post(
            reverse("password-login"),
            {
                "email": user.email,
                "password": new_password,
                "next": login_page.context["next_url"],
            },
        )

        self.assertEqual(logged_in.status_code, 302)
        self.assertEqual(logged_in["Location"], self.authorization_url)
