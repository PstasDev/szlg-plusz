import base64
from datetime import timedelta
from types import SimpleNamespace

from django.core.cache import cache
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone
from oauth2_provider.models import AccessToken, Application

from .models import CustomUser, InstitutionalRole, ManualGroup
from .oauth import SZLGPlusOAuth2Validator

SECRET = "test-client-secret"


def basic(client_id, secret):
    credentials = base64.b64encode(f"{client_id}:{secret}".encode()).decode()
    return {"Authorization": f"Basic {credentials}"}


class PublicRoleAPITests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.holder = CustomUser.objects.create_user(
            email="minta.anna@szlgbp.hu",
            password="test-password-123",
            first_name="Anna",
            last_name="Minta",
            phone="+36301234567",
        )
        cls.member = CustomUser.objects.create_user(
            email="tag.bela@szlgbp.hu",
            password="test-password-123",
            first_name="Béla",
            last_name="Tag",
        )
        cls.studio = ManualGroup.objects.create(name="Stúdió", slug="studio")
        cls.member.manual_groups.add(cls.studio)
        cls.lead = InstitutionalRole.objects.create(
            name="Stúdióvezető", slug="studiovezeto", group=cls.studio, is_public=True
        )
        cls.lead.assignments.create(user=cls.holder)
        cls.internal = InstitutionalRole.objects.create(
            name="Kulcsfelelős", slug="kulcsfelelos", group=cls.studio
        )
        cls.internal.assignments.create(user=cls.member)
        cls.confidential = cls.create_application("confidential", SECRET)
        cls.public = cls.create_application("public", "")
        cls.url = reverse("api-role-list")

    @classmethod
    def create_application(cls, client_type, secret):
        return Application.objects.create(
            name=client_type,
            client_type=client_type,
            client_secret=secret,
            authorization_grant_type=Application.GRANT_AUTHORIZATION_CODE,
            redirect_uris="https://app.example.org/callback/",
        )

    def setUp(self):
        cache.clear()
        self.auth = basic(self.confidential.client_id, SECRET)

    def token(self, user, expires=timedelta(hours=1)):
        token = AccessToken.objects.create(
            user=user,
            application=self.public,
            token=f"token-{user.pk}-{expires.total_seconds()}",
            expires=timezone.now() + expires,
            scope="openid",
        )
        return {"Authorization": f"Bearer {token.token}"}

    def test_confidential_client_reads_public_roles_without_a_grant(self):
        response = self.client.get(self.url, headers=self.auth)

        self.assertEqual(response.status_code, 200)
        roles = {role["key"]: role for role in response.json()["roles"]}
        self.assertEqual(
            roles["szerepkor-studio:studiovezeto"],
            {
                "key": "szerepkor-studio:studiovezeto",
                "name": "Stúdióvezető",
                "description": "",
                "group": {"key": "manual-studio", "name": "Stúdió"},
                "holders": [{"name": "Minta Anna", "email": "minta.anna@szlgbp.hu"}],
            },
        )
        self.assertEqual(roles["szerepkor-intezmenyvezeto"]["holders"], [])
        self.assertNotContains(response, "Kulcsfelelős")
        self.assertNotContains(response, "tag.bela")
        self.assertIn("private", response["Cache-Control"])
        self.assertIn("Authorization", response["Vary"])

    def test_list_can_be_filtered_by_group(self):
        for group in ("studio", "manual-studio"):
            with self.subTest(group=group):
                response = self.client.get(self.url, {"group": group}, headers=self.auth)
                self.assertEqual(
                    [role["name"] for role in response.json()["roles"]], ["Stúdióvezető"]
                )

    def test_single_role_and_hidden_roles(self):
        def get(key):
            return self.client.get(reverse("api-role-detail", args=[key]), headers=self.auth)

        self.assertEqual(get(self.lead.directory_key).json()["name"], "Stúdióvezető")
        self.assertEqual(get(self.internal.directory_key).status_code, 404)
        self.assertEqual(get("szerepkor-nincs").status_code, 404)

    def test_access_token_works_with_any_scope(self):
        response = self.client.get(self.url, headers=self.token(self.member))
        self.assertEqual(response.status_code, 200)

    def test_invalid_credentials_are_rejected(self):
        expired = self.token(self.member, timedelta(hours=-1))
        inactive = self.token(self.holder)
        CustomUser.objects.filter(pk=self.holder.pk).update(is_active=False)
        for name, headers in {
            "none": {},
            "wrong secret": basic(self.confidential.client_id, "wrong"),
            "empty secret": basic(self.confidential.client_id, ""),
            "public client": basic(self.public.client_id, ""),
            "unknown client": basic("unknown", SECRET),
            "malformed basic": {"Authorization": "Basic ???"},
            "unknown token": {"Authorization": "Bearer nope"},
            "expired token": expired,
            "inactive user": inactive,
        }.items():
            with self.subTest(name):
                response = self.client.get(self.url, headers=headers)
                self.assertEqual(response.status_code, 401)
                self.assertIn("WWW-Authenticate", response)

    def test_session_and_query_credentials_are_not_accepted(self):
        self.client.force_login(self.member)
        query = {"client_id": self.confidential.client_id, "client_secret": SECRET}
        self.assertEqual(self.client.get(self.url, query).status_code, 401)
        token = self.token(self.member)["Authorization"].removeprefix("Bearer ")
        self.assertEqual(
            self.client.get(self.url, {"access_token": token}).status_code, 401
        )

    def test_inactive_and_former_holders_and_private_addresses_are_hidden(self):
        self.lead.assignments.create(
            user=self.member, ends_on=timezone.localdate() - timedelta(days=1)
        )
        outsider = CustomUser.objects.create_user(
            email="kulsos@example.org", password="test-password-123", last_name="Külsős"
        )
        self.lead.assignments.create(user=outsider)
        CustomUser.objects.filter(pk=self.holder.pk).update(is_active=False)

        response = self.client.get(
            reverse("api-role-detail", args=[self.lead.directory_key]), headers=self.auth
        )
        self.assertEqual(
            response.json()["holders"], [{"name": "Külsős", "email": None}]
        )

    def test_only_reading_is_allowed(self):
        self.assertEqual(self.client.post(self.url, headers=self.auth).status_code, 405)

    def test_requests_are_rate_limited_per_credential(self):
        from . import role_api

        original, role_api.RATE_LIMIT = role_api.RATE_LIMIT, "1/m"
        self.addCleanup(setattr, role_api, "RATE_LIMIT", original)
        self.assertEqual(self.client.get(self.url, headers=self.auth).status_code, 200)
        self.assertEqual(self.client.get(self.url, headers=self.auth).status_code, 429)
        self.assertEqual(
            self.client.get(self.url, headers=self.token(self.member)).status_code, 200
        )

    def test_school_roles_claim_lists_the_users_own_roles(self):
        def claims(user, *scopes):
            return SZLGPlusOAuth2Validator().get_oidc_claims(
                None, None, SimpleNamespace(user=user, scopes=["openid", *scopes])
            )

        self.assertEqual(
            claims(self.member, "groups")["school_roles"],
            [
                {
                    "key": "szerepkor-studio:kulcsfelelos",
                    "name": "Kulcsfelelős",
                    "group": "manual-studio",
                }
            ],
        )
        self.assertNotIn("school_roles", claims(self.member))
