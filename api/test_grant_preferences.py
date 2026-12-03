from datetime import timedelta

from django.test import TestCase, override_settings
from django.utils import timezone
from oauth2_provider.models import Application

from .grant_preferences import (
    effective_interaction_mode,
    preference_declaration_is_due,
    record_authorization,
)
from .models import (
    CustomUser,
    GlobalConfig,
    GrantPreferencePromptState,
    UserAppConnection,
)


@override_settings(
    SECURE_SSL_REDIRECT=False,
    SESSION_COOKIE_SECURE=False,
    CSRF_COOKIE_SECURE=False,
)
class UserGrantPreferenceTests(TestCase):
    def setUp(self):
        self.user = CustomUser.objects.create_user(email="grant-pref@example.org")
        self.application = Application.objects.create(
            name="Grant Preferences",
            user=self.user,
            client_type=Application.CLIENT_PUBLIC,
            authorization_grant_type=Application.GRANT_AUTHORIZATION_CODE,
            redirect_uris="https://client.example/callback",
            algorithm=Application.RS256_ALGORITHM,
        )

    def test_user_default_can_be_updated_from_profile_settings(self):
        self.client.force_login(self.user)

        response = self.client.post(
            "/account/profile/preferences/",
            {"grant_interaction_default": UserAppConnection.InteractionMode.AUTOMATIC},
        )

        self.assertRedirects(response, "/dashboard/", fetch_redirect_response=False)
        self.user.refresh_from_db()
        self.assertEqual(
            self.user.grant_interaction_default,
            UserAppConnection.InteractionMode.AUTOMATIC,
        )

    def test_inherited_connection_uses_user_default_and_explicit_mode_wins(self):
        connection = UserAppConnection.objects.create(
            user=self.user,
            application=self.application,
            scopes=["openid"],
        )
        self.assertEqual(
            effective_interaction_mode(self.user, connection),
            UserAppConnection.InteractionMode.CONFIRM,
        )

        self.user.grant_interaction_default = UserAppConnection.InteractionMode.AUTOMATIC
        self.user.save(update_fields=["grant_interaction_default"])
        self.assertEqual(
            effective_interaction_mode(self.user, connection),
            UserAppConnection.InteractionMode.AUTOMATIC,
        )

        connection.interaction_mode = UserAppConnection.InteractionMode.CONFIRM
        self.assertEqual(
            effective_interaction_mode(self.user, connection),
            UserAppConnection.InteractionMode.CONFIRM,
        )

    def test_declaration_frequency_can_be_per_app_or_per_user(self):
        config = GlobalConfig.get_solo()
        config.grant_preference_prompt_frequency = (
            GlobalConfig.GrantPreferenceFrequency.EVERY_N_APP
        )
        config.grant_preference_prompt_every_n_grants = 2
        config.save()

        self.assertTrue(preference_declaration_is_due(self.user, self.application))
        record_authorization(self.user, self.application, declaration_made=True)
        self.assertFalse(preference_declaration_is_due(self.user, self.application))
        record_authorization(self.user, self.application)
        record_authorization(self.user, self.application)
        self.assertTrue(preference_declaration_is_due(self.user, self.application))

        config.grant_preference_prompt_frequency = (
            GlobalConfig.GrantPreferenceFrequency.EVERY_N_USER
        )
        config.save()
        user_state = GrantPreferencePromptState.objects.get(
            user=self.user, application__isnull=True
        )
        user_state.last_declared_authorization_count = user_state.authorization_count
        user_state.last_declared_at = timezone.now()
        user_state.save(
            update_fields=(
                "last_declared_authorization_count",
                "last_declared_at",
            )
        )
        self.assertFalse(preference_declaration_is_due(self.user, self.application))

        other_application = Application.objects.create(
            name="Another App",
            user=self.user,
            client_type=Application.CLIENT_PUBLIC,
            authorization_grant_type=Application.GRANT_AUTHORIZATION_CODE,
            redirect_uris="https://another.example/callback",
            algorithm=Application.RS256_ALGORITHM,
        )
        record_authorization(self.user, other_application)
        self.assertFalse(preference_declaration_is_due(self.user, self.application))
        record_authorization(self.user, other_application)
        self.assertTrue(preference_declaration_is_due(self.user, self.application))

        user_state.refresh_from_db()
        user_state.last_declared_at = timezone.now() - timedelta(days=181)
        user_state.save(update_fields=["last_declared_at"])
        config.grant_preference_prompt_frequency = (
            GlobalConfig.GrantPreferenceFrequency.EVERY_N_DAYS
        )
        config.save()
        self.assertTrue(preference_declaration_is_due(self.user, self.application))
