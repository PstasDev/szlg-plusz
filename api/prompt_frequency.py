from datetime import timedelta

from django.db import transaction
from django.utils import timezone

from .models import GlobalConfig, UserPromptState


def _login_prompt_settings(config, prompt_kind):
    if prompt_kind == UserPromptState.PromptKind.STUDENT_PROFILE:
        return (
            config.student_profile_prompt_frequency,
            config.student_profile_prompt_every_n_logins,
            config.student_profile_prompt_interval_days,
        )
    if prompt_kind == UserPromptState.PromptKind.PASSKEY:
        return (
            config.passkey_prompt_frequency,
            config.passkey_prompt_every_n_logins,
            config.passkey_prompt_interval_days,
        )
    raise ValueError(f"Unknown prompt kind: {prompt_kind}")


def _frequency_is_due(frequency, every_n_logins, interval_days, state, now, *, count_login):
    if frequency == GlobalConfig.LoginPromptFrequency.NEVER:
        return False
    if frequency == GlobalConfig.LoginPromptFrequency.EVERY_LOGIN:
        return count_login

    if state.last_prompted_at is None:
        return True

    if frequency == GlobalConfig.LoginPromptFrequency.EVERY_N_LOGINS:
        return (
            state.eligible_login_count - state.last_prompt_login_count
            >= every_n_logins
        )

    if frequency == GlobalConfig.LoginPromptFrequency.EVERY_N_DAYS:
        return now >= state.last_prompted_at + timedelta(days=interval_days)

    if frequency == GlobalConfig.LoginPromptFrequency.RECOMMENDED:
        return now >= state.last_prompted_at + timedelta(days=interval_days)

    return False


def should_show_login_prompt(
    user,
    prompt_kind,
    *,
    device_key="",
    count_login=True,
):
    """Count an eligible login and atomically decide whether to show its prompt.

    For the recommended policy, the first eligible login is prompted and later
    prompts are separated by the configured interval. Passkey callers supply a
    stable per-browser key; profile-completion callers use the empty key.
    """
    config = GlobalConfig.get_solo()
    frequency, every_n_logins, interval_days = _login_prompt_settings(
        config, prompt_kind
    )
    if frequency == GlobalConfig.LoginPromptFrequency.NEVER:
        return False

    now = timezone.now()
    with transaction.atomic():
        state, _ = UserPromptState.objects.get_or_create(
            user=user,
            prompt_kind=prompt_kind,
            device_key=device_key,
        )
        state = UserPromptState.objects.select_for_update().get(pk=state.pk)
        if count_login:
            state.eligible_login_count += 1

        show = _frequency_is_due(
            frequency,
            every_n_logins,
            interval_days,
            state,
            now,
            count_login=count_login,
        )
        if show:
            state.last_prompted_at = now
            state.last_prompt_login_count = state.eligible_login_count
        if count_login or show:
            state.save(
                update_fields=(
                    "eligible_login_count",
                    "last_prompted_at",
                    "last_prompt_login_count",
                )
            )
        return show
