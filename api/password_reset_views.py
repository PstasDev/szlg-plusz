from django.contrib.auth import views as auth_views
from django.urls import reverse_lazy
from django.utils.decorators import method_decorator
from django_ratelimit.decorators import ratelimit

from .auth_continuation import get_auth_continuation, resolve_auth_continuation
from .forms import SZLGPasswordResetForm


class AuthContinuationViewMixin:
    def dispatch(self, request, *args, **kwargs):
        supplied_next = request.GET.get("next")
        if request.method == "POST":
            supplied_next = request.POST.get("next", supplied_next)
        resolve_auth_continuation(request, supplied_next)
        return super().dispatch(request, *args, **kwargs)

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["next_url"] = get_auth_continuation(self.request) or ""
        return context


@method_decorator(
    ratelimit(key="ip", rate="10/h", method="POST", block=True),
    name="dispatch",
)
@method_decorator(
    ratelimit(key="post:email", rate="3/h", method="POST", block=True),
    name="dispatch",
)
class PasswordResetRequestView(
    AuthContinuationViewMixin, auth_views.PasswordResetView
):
    template_name = "registration/password_reset_form.html"
    email_template_name = "registration/password_reset_email.txt"
    html_email_template_name = "emails/password_reset.html"
    subject_template_name = "registration/password_reset_subject.txt"
    form_class = SZLGPasswordResetForm
    success_url = reverse_lazy("password-reset-done")


class PasswordResetSentView(AuthContinuationViewMixin, auth_views.PasswordResetDoneView):
    template_name = "registration/password_reset_done.html"


@method_decorator(
    ratelimit(key="ip", rate="20/h", method="POST", block=True),
    name="dispatch",
)
class PasswordResetConfirmView(
    AuthContinuationViewMixin, auth_views.PasswordResetConfirmView
):
    template_name = "registration/password_reset_confirm.html"
    success_url = reverse_lazy("password-reset-complete")


class PasswordResetFinishedView(
    AuthContinuationViewMixin, auth_views.PasswordResetCompleteView
):
    template_name = "registration/password_reset_complete.html"
