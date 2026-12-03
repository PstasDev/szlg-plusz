from datetime import timedelta
from unittest.mock import patch

from django.test import TestCase
from django.utils import timezone

from .models import CustomUser, GlobalConfig, UserPromptState
from .prompt_frequency import should_show_login_prompt


class LoginPromptFrequencyTests(TestCase):
    def setUp(self):
        self.user = CustomUser.objects.create_user(email="prompt@example.org")
        self.config = GlobalConfig.get_solo()

    def test_recommended_policy_shows_once_then_waits_for_interval(self):
        first_prompt = timezone.now()
        with patch("api.prompt_frequency.timezone.now", return_value=first_prompt):
            self.assertTrue(
                should_show_login_prompt(
                    self.user, UserPromptState.PromptKind.STUDENT_PROFILE
                )
            )
        with patch(
            "api.prompt_frequency.timezone.now",
            return_value=first_prompt + timedelta(days=29),
        ):
            self.assertFalse(
                should_show_login_prompt(
                    self.user, UserPromptState.PromptKind.STUDENT_PROFILE
                )
            )
        with patch(
            "api.prompt_frequency.timezone.now",
            return_value=first_prompt + timedelta(days=30),
        ):
            self.assertTrue(
                should_show_login_prompt(
                    self.user, UserPromptState.PromptKind.STUDENT_PROFILE
                )
            )

    def test_every_n_eligible_logins_counts_from_the_last_prompt(self):
        self.config.student_profile_prompt_frequency = (
            GlobalConfig.LoginPromptFrequency.EVERY_N_LOGINS
        )
        self.config.student_profile_prompt_every_n_logins = 3
        self.config.save()

        self.assertTrue(
            should_show_login_prompt(
                self.user, UserPromptState.PromptKind.STUDENT_PROFILE
            )
        )
        for _ in range(2):
            self.assertFalse(
                should_show_login_prompt(
                    self.user, UserPromptState.PromptKind.STUDENT_PROFILE
                )
            )
        self.assertTrue(
            should_show_login_prompt(
                self.user, UserPromptState.PromptKind.STUDENT_PROFILE
            )
        )

    def test_never_displays_nothing_and_every_login_displays_each_time(self):
        self.config.student_profile_prompt_frequency = (
            GlobalConfig.LoginPromptFrequency.NEVER
        )
        self.config.save()
        self.assertFalse(
            should_show_login_prompt(
                self.user, UserPromptState.PromptKind.STUDENT_PROFILE
            )
        )
        self.assertFalse(UserPromptState.objects.exists())

        self.config.student_profile_prompt_frequency = (
            GlobalConfig.LoginPromptFrequency.EVERY_LOGIN
        )
        self.config.save()
        self.assertTrue(
            should_show_login_prompt(
                self.user, UserPromptState.PromptKind.STUDENT_PROFILE
            )
        )
        self.assertTrue(
            should_show_login_prompt(
                self.user, UserPromptState.PromptKind.STUDENT_PROFILE
            )
        )

    def test_passkey_prompt_frequency_is_tracked_per_browser(self):
        self.assertTrue(
            should_show_login_prompt(
                self.user,
                UserPromptState.PromptKind.PASSKEY,
                device_key="browser-one-device-key-0001",
            )
        )
        self.assertFalse(
            should_show_login_prompt(
                self.user,
                UserPromptState.PromptKind.PASSKEY,
                device_key="browser-one-device-key-0001",
            )
        )
        self.assertTrue(
            should_show_login_prompt(
                self.user,
                UserPromptState.PromptKind.PASSKEY,
                device_key="browser-two-device-key-0002",
            )
        )
