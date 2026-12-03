from datetime import timedelta

from django.db import transaction
from django.utils import timezone

from .models import (
    GrantPreferencePromptState,
    GlobalConfig,
    UserAppConnection,
)


def effective_interaction_mode(user, connection):
    if connection.interaction_mode == UserAppConnection.InteractionMode.INHERIT:
        return user.grant_interaction_default
    return connection.interaction_mode


def _state_for(user, application):
    state, _ = GrantPreferencePromptState.objects.get_or_create(
        user=user,
        application=application,
    )
    return GrantPreferencePromptState.objects.select_for_update().get(pk=state.pk)


def preference_declaration_is_due(user, application):
    config = GlobalConfig.get_solo()
    frequency = config.grant_preference_prompt_frequency
    if frequency == GlobalConfig.GrantPreferenceFrequency.NEVER:
        return False

    state_application = (
        application
        if frequency == GlobalConfig.GrantPreferenceFrequency.EVERY_N_APP
        else None
    )
    state = GrantPreferencePromptState.objects.filter(
        user=user,
        application=state_application,
    ).first()
    if state is None or state.last_declared_at is None:
        return True

    if frequency in (
        GlobalConfig.GrantPreferenceFrequency.EVERY_N_APP,
        GlobalConfig.GrantPreferenceFrequency.EVERY_N_USER,
    ):
        return (
            state.authorization_count - state.last_declared_authorization_count
            >= config.grant_preference_prompt_every_n_grants
        )
    if frequency == GlobalConfig.GrantPreferenceFrequency.EVERY_N_DAYS:
        return timezone.now() >= state.last_declared_at + timedelta(
            days=config.grant_preference_prompt_interval_days
        )
    return False


def record_authorization(user, application, *, declaration_made=False):
    """Count an approved authorization for app and user cadence policies."""
    now = timezone.now()
    with transaction.atomic():
        app_state = _state_for(user, application)
        user_state = _state_for(user, None)
        app_state.authorization_count += 1
        user_state.authorization_count += 1

        if declaration_made:
            for state in (app_state, user_state):
                state.last_declared_at = now
                state.last_declared_authorization_count = state.authorization_count

        app_state.save(
            update_fields=(
                "authorization_count",
                "last_declared_at",
                "last_declared_authorization_count",
            )
        )
        user_state.save(
            update_fields=(
                "authorization_count",
                "last_declared_at",
                "last_declared_authorization_count",
            )
        )


def mark_preference_declaration(user, application=None):
    """Treat an explicit settings-page change as the user's declaration."""
    now = timezone.now()
    with transaction.atomic():
        states = [_state_for(user, None)]
        if application is not None:
            states.insert(0, _state_for(user, application))
        for state in states:
            state.last_declared_at = now
            state.last_declared_authorization_count = state.authorization_count
            state.save(
                update_fields=(
                    "last_declared_at",
                    "last_declared_authorization_count",
                )
            )


def set_connection_interaction_mode(connection, *, automatic):
    if automatic:
        connection.interaction_mode = UserAppConnection.InteractionMode.AUTOMATIC
    elif connection.interaction_mode == UserAppConnection.InteractionMode.AUTOMATIC:
        connection.interaction_mode = UserAppConnection.InteractionMode.INHERIT
