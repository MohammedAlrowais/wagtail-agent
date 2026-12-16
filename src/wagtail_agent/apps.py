from django.apps import AppConfig
from django.utils.translation import gettext_lazy as _


class WagtailAgentConfig(AppConfig):
    name = "wagtail_agent"
    label = "wagtail_agent"
    verbose_name = _("Wagtail AI agent")
    default_auto_field = "django.db.models.BigAutoField"

    def ready(self):
        from . import signals  # noqa: F401, PLC0415
