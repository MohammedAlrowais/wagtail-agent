from django.contrib.auth.models import Permission
from django.urls import path
from django.urls import reverse
from django.utils.translation import gettext_lazy as _
from wagtail import hooks
from wagtail.admin.menu import MenuItem

from . import views
from .tools.bulk import BULK_TOOLS
from .tools.deletes import DELETE_TOOLS
from .tools.groups import GROUP_TOOLS
from .tools.media import MEDIA_TOOLS
from .tools.pages import PAGE_TOOLS
from .tools.read import BUILTIN_TOOLS
from .tools.redirects import REDIRECT_TOOLS
from .tools.snippets import SNIPPET_TOOLS
from .tools.translate import TRANSLATE_TOOLS
from .tools.users import USER_TOOLS


@hooks.register("register_admin_urls")
def register_urls():
    return [
        path("agent/", views.chat, name="wagtail_agent_chat"),
        path("agent/c/<int:conversation_id>/", views.chat, name="wagtail_agent_conversation"),
        path("agent/c/<int:conversation_id>/messages/", views.messages_fragment, name="wagtail_agent_messages"),
        path("agent/c/<int:conversation_id>/delete/", views.delete_conversation, name="wagtail_agent_delete"),
        path("agent/send/", views.send, name="wagtail_agent_send"),
        path("agent/uploads/", views.upload, name="wagtail_agent_upload"),
        path("agent/uploads/<int:upload_id>/", views.upload_file, name="wagtail_agent_upload_file"),
        path("agent/cards/<int:proposal_id>/confirm/", views.confirm, name="wagtail_agent_confirm"),
        path("agent/cards/<int:proposal_id>/cancel/", views.cancel, name="wagtail_agent_cancel"),
        path("agent/cards/<int:proposal_id>/preview/<int:index>/", views.preview, name="wagtail_agent_preview"),
        path("agent/pages/<int:page_id>/preview/", views.page_preview, name="wagtail_agent_page_preview"),
        path("agent/settings/", views.agent_settings, name="wagtail_agent_settings"),
        path("agent/settings/models/", views.agent_models, name="wagtail_agent_models"),
        path("agent/activity/", views.activity, name="wagtail_agent_activity"),
    ]


@hooks.register("register_agent_tools")
def register_builtin_tools():
    return [
        *BUILTIN_TOOLS,
        *PAGE_TOOLS,
        *SNIPPET_TOOLS,
        *MEDIA_TOOLS,
        *USER_TOOLS,
        *GROUP_TOOLS,
        *REDIRECT_TOOLS,
        *DELETE_TOOLS,
        *BULK_TOOLS,
        *TRANSLATE_TOOLS,
    ]


@hooks.register("register_permissions")
def register_permissions():
    return Permission.objects.filter(content_type__app_label="wagtail_agent", codename="use_agent")


class AgentMenuItem(MenuItem):
    def is_shown(self, request):
        return views.can_use(request.user)


class SuperuserMenuItem(MenuItem):
    def is_shown(self, request):
        return request.user.is_superuser


@hooks.register("register_admin_menu_item")
def agent_menu_item():
    return AgentMenuItem(
        _("AI assistant"), reverse("wagtail_agent_chat"), name="ai-assistant", icon_name="comment", order=150
    )


@hooks.register("register_settings_menu_item")
def agent_settings_menu_item():
    return SuperuserMenuItem(
        _("AI agent"), reverse("wagtail_agent_settings"), name="ai-agent-settings", icon_name="cogs", order=810
    )


@hooks.register("register_reports_menu_item")
def agent_activity_menu_item():
    return SuperuserMenuItem(
        _("AI agent activity"),
        reverse("wagtail_agent_activity"),
        name="ai-agent-activity",
        icon_name="history",
        order=900,
    )
