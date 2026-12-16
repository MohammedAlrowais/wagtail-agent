"""Tools for redirects; offered only when ``wagtail.contrib.redirects`` is installed."""

from urllib.parse import urlparse

from django.apps import apps
from django.core.exceptions import ValidationError
from django.core.validators import URLValidator
from django.utils.translation import gettext as _
from django.utils.translation import gettext_lazy
from wagtail.log_actions import log
from wagtail.models import Page
from wagtail.models import Site
from wagtail.permission_policies import ModelPermissionPolicy

from .base import Prepared
from .base import Tool
from .base import ToolError
from .base import WriteTool


def installed():
    return apps.is_installed("wagtail.contrib.redirects")


def redirect_model():
    from wagtail.contrib.redirects.models import Redirect  # noqa: PLC0415

    return Redirect


def _allowed(context, action):
    return installed() and ModelPermissionPolicy(redirect_model()).user_has_permission(context.user, action)


def _describe(redirect):
    target = redirect.redirect_page.url_path if redirect.redirect_page_id else redirect.redirect_link
    return {
        "id": redirect.pk,
        "old_path": redirect.old_path,
        "site": redirect.site.hostname if redirect.site_id else None,
        "to": target,
        "to_page_id": redirect.redirect_page_id,
        "permanent": redirect.is_permanent,
    }


class SearchRedirects(Tool):
    name = "search_redirects"
    label = gettext_lazy("Search redirects")
    description = "Find redirects by old path or target."
    input_schema = {
        "type": "object",
        "properties": {"query": {"type": "string"}, "limit": {"type": "integer", "minimum": 1, "maximum": 50}},
        "additionalProperties": False,
    }

    def is_available(self, context):
        return installed() and ModelPermissionPolicy(redirect_model()).user_has_any_permission(
            context.user, ["add", "change", "delete"]
        )

    def run(self, context, query="", limit=20):
        from django.db.models import Q  # noqa: PLC0415

        redirects = redirect_model().objects.select_related("site", "redirect_page")
        if query:
            redirects = redirects.filter(Q(old_path__icontains=query) | Q(redirect_link__icontains=query))
        return {"total": redirects.count(), "items": [_describe(r) for r in redirects.order_by("old_path")[:limit]]}


def _local_path(url):
    """The redirect path ``url`` leads to when it is on one of the sites, else None."""
    host = urlparse(url).hostname
    if host and Site.objects.filter(hostname__iexact=host).exists():
        return redirect_model().normalise_path(url)
    return None


REDIRECT_PROPERTIES = {
    "old_path": {"type": "string", "description": 'The path to redirect from, e.g. "/old-news/".'},
    "site_id": {"type": "integer", "description": "Leave out for all sites."},
    "to_page_id": {"type": "integer"},
    "to_url": {"type": "string"},
    "permanent": {"type": "boolean", "description": "Default true (301)."},
}


class _RedirectTool(WriteTool):
    action = "add"

    def is_available(self, context):
        return _allowed(context, self.action)

    def fill(self, redirect, arguments, context):
        model = redirect_model()
        if "old_path" in arguments:
            if not arguments["old_path"].strip():
                msg = "old_path is empty: give the path to redirect from."
                raise ToolError(msg)
            redirect.old_path = model.normalise_path(arguments["old_path"])
        if arguments.get("all_sites"):
            if "site_id" in arguments:
                msg = "Give either site_id or all_sites, not both."
                raise ToolError(msg)
            redirect.site = None
        if "site_id" in arguments:
            redirect.site = Site.objects.filter(pk=arguments["site_id"]).first()
            if redirect.site is None:
                msg = f"No site with id {arguments['site_id']}."
                raise ToolError(msg)
        if arguments.get("to_page_id") and arguments.get("to_url"):
            msg = "Give either to_page_id or to_url, not both."
            raise ToolError(msg)
        if arguments.get("to_page_id"):
            from .pages import _page  # noqa: PLC0415

            redirect.redirect_page = _page(context, arguments["to_page_id"])
            redirect.redirect_link = ""
        elif arguments.get("to_url"):
            try:
                URLValidator()(arguments["to_url"])
            except ValidationError as exc:
                raise ToolError(f"{arguments['to_url']!r} is not a full URL (https://…).") from exc
            redirect.redirect_link = arguments["to_url"]
            redirect.redirect_page = None
        if "permanent" in arguments:
            redirect.is_permanent = bool(arguments["permanent"])
        if (
            not redirect.redirect_page_id
            and not redirect.redirect_link
            and not isinstance(redirect.redirect_page, Page)
        ):
            msg = "A redirect needs to_page_id or to_url."
            raise ToolError(msg)
        clash = model.objects.filter(old_path=redirect.old_path, site=redirect.site).exclude(pk=redirect.pk)
        if clash.exists():
            msg = f"There is already a redirect from {redirect.old_path} for this site (id {clash.first().pk})."
            raise ToolError(msg)
        target = None if redirect.redirect_page else _local_path(redirect.redirect_link)
        if target:
            # The middleware only redirects paths that 404, so a link back to the old path never ends.
            back = model.objects.filter(old_path=target, redirect_page__isnull=True).exclude(pk=redirect.pk)
            if target == redirect.old_path or any(_local_path(r.redirect_link) == redirect.old_path for r in back):
                msg = f"{redirect.redirect_link} leads back to {redirect.old_path}: the redirect would loop."
                raise ToolError(msg)
        try:
            redirect.full_clean(validate_unique=False)
        except ValidationError as exc:
            raise ToolError("; ".join(f"{k}: {m}" for k, ms in exc.message_dict.items() for m in ms)) from exc
        return redirect

    def rows(self, redirect):
        target = redirect.redirect_page.url_path if redirect.redirect_page else redirect.redirect_link
        return [
            {"label": _("From"), "value": redirect.old_path, "assumed": False},
            {"label": _("To"), "value": target, "assumed": False},
            {"label": _("Site"), "value": str(redirect.site) if redirect.site else _("All sites"), "assumed": False},
            {"label": _("Permanent"), "value": _("Yes") if redirect.is_permanent else _("No"), "assumed": False},
        ]


class CreateRedirect(_RedirectTool):
    name = "create_redirect"
    label = gettext_lazy("Create redirect")
    description = "Prepare a redirect from an old path to a page or a URL."
    input_schema = {
        "type": "object",
        "properties": REDIRECT_PROPERTIES,
        "required": ["old_path"],
        "additionalProperties": False,
    }

    def prepare(self, context, **arguments):
        redirect = self.fill(redirect_model()(), arguments, context)
        return Prepared(title=_("Redirect %(path)s") % {"path": redirect.old_path}, rows=self.rows(redirect))

    def apply(self, context, arguments, state):
        redirect = self.fill(redirect_model()(), arguments, context)
        redirect.save()
        log(instance=redirect, action="wagtail.create", user=context.user)
        return {"summary": _("Redirect from %(path)s created.") % {"path": redirect.old_path}, "object_id": redirect.pk}


class EditRedirect(_RedirectTool):
    name = "edit_redirect"
    label = gettext_lazy("Edit redirect")
    action = "change"
    description = "Prepare changes to a redirect (see search_redirects for ids)."
    input_schema = {
        "type": "object",
        "properties": {
            "id": {"type": "integer"},
            **REDIRECT_PROPERTIES,
            "all_sites": {"type": "boolean", "description": "true to make the redirect work on all sites."},
        },
        "required": ["id"],
        "additionalProperties": False,
    }

    def get(self, arguments):
        redirect = redirect_model().objects.filter(pk=arguments["id"]).first()
        if redirect is None:
            msg = f"No redirect with id {arguments['id']}."
            raise ToolError(msg)
        return redirect

    def prepare(self, context, **arguments):
        redirect = self.fill(self.get(arguments), {k: v for k, v in arguments.items() if k != "id"}, context)
        return Prepared(title=_("Change redirect %(path)s") % {"path": redirect.old_path}, rows=self.rows(redirect))

    def apply(self, context, arguments, state):
        redirect = self.fill(self.get(arguments), {k: v for k, v in arguments.items() if k != "id"}, context)
        redirect.save()
        log(instance=redirect, action="wagtail.edit", user=context.user)
        return {"summary": _("Redirect from %(path)s changed.") % {"path": redirect.old_path}, "object_id": redirect.pk}


REDIRECT_TOOLS = [SearchRedirects, CreateRedirect, EditRedirect]
