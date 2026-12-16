"""Tools that only read. Each one shows only what the user could see in the admin."""

from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.db.models import Q
from django.utils import timezone
from django.utils.translation import gettext_lazy as _
from django.utils.translation import ngettext
from wagtail.admin.admin_url_finder import AdminURLFinder
from wagtail.models import Collection
from wagtail.models import Locale
from wagtail.models import Page
from wagtail.models import Site
from wagtail.permission_policies import ModelPermissionPolicy
from wagtail.permission_policies.pages import PagePermissionPolicy

from . import schema
from .base import Tool
from .base import ToolError
from .base import found
from .people import display_name

ANY_MODEL_ACTION = ["add", "change", "delete", "view"]


def _limit(value, default=20, most=50):
    try:
        return max(1, min(int(value or default), most))
    except (TypeError, ValueError):
        return default


def _search_ids(queryset, query, most=500):
    """Ids of up to ``most`` ``queryset`` objects matching ``query`` in the search index.

    The search runs inside ``queryset``, so matches the user can't see don't crowd out the ones they can.
    Filters the index can't apply (no FilterField) are applied as an id subquery instead.
    """
    model = queryset.model
    if not hasattr(model.objects, "search"):
        return []  # not indexed: the callers fall back to titles
    for candidates in (queryset, model.objects.filter(pk__in=queryset.values("pk"))):
        try:
            return [obj.pk for obj in candidates.search(query)[:most]]
        except Exception:  # noqa: BLE001, S112 - a filter the backend can't apply, or no index
            continue
    return []


def _edit_url(user, obj):
    return AdminURLFinder(user).get_edit_url(obj)


# --- the site ------------------------------------------------------------------------


class GetSiteOverview(Tool):
    name = "get_site_overview"
    label = _("Site overview")
    description = (
        "The sites of this Wagtail installation with their home pages, the content languages (locales), "
        "today's date, and the page types that exist. Call this first when you need to know where content lives."
    )

    def run(self, context):
        explorable = PagePermissionPolicy().explorable_instances(context.user)
        sites = []
        # Only sites whose home page the user could reach in the page explorer.
        for site in (
            Site.objects.filter(root_page__in=explorable)
            .select_related("root_page")
            .order_by("-is_default_site", "hostname")
        ):
            sites.append(
                {
                    "name": site.site_name or site.hostname,
                    "hostname": site.hostname,
                    "is_default": site.is_default_site,
                    "home_page": {"id": site.root_page_id, "title": site.root_page.title},
                }
            )
        counts = {}
        for page in explorable.exclude(depth=1).select_related("content_type"):
            model = page.content_type.model_class()
            if model is not None:
                counts[schema.label(model)] = counts.get(schema.label(model), 0) + 1
        return {
            "today": timezone.localdate().isoformat(),
            "sites": sites,
            "locales": [
                {"id": locale.pk, "language_code": locale.language_code, "name": locale.get_display_name()}
                for locale in Locale.objects.all()
            ]
            if getattr(settings, "WAGTAIL_I18N_ENABLED", False)
            else [],
            "page_types": [
                {
                    "model": schema.label(model),
                    "name": str(model._meta.verbose_name),
                    "pages": counts.get(schema.label(model), 0),
                }  # noqa: SLF001
                for model in schema.page_models()
                if model is not Page
            ],
        }

    def summarize(self, result):
        sites, types = len(result["sites"]), len(result["page_types"])
        return ", ".join(
            [
                ngettext("%(count)s site", "%(count)s sites", sites) % {"count": sites},
                ngettext("%(count)s page type", "%(count)s page types", types) % {"count": types},
            ]
        )


class DescribeModel(Tool):
    name = "describe_model"
    label = _("Read content type")
    description = (
        "The fields of a page type or snippet type, as editors see them in the admin: names, types, "
        "required fields, length limits, choices, StreamField blocks, rich-text features, and for pages "
        "where they may be created. Use it before reading or writing content of that type."
    )
    input_schema = {
        "type": "object",
        "properties": {"model": {"type": "string", "description": 'The model label, e.g. "news.NewsPage".'}},
        "required": ["model"],
        "additionalProperties": False,
    }

    def run(self, context, model):
        found = schema.find_model(model)
        if found is None:
            msg = f"No page or snippet type called {model!r}. Use get_site_overview or list_snippet_types."
            raise ToolError(msg)
        if not schema.is_page_model(found) and not ModelPermissionPolicy(found).user_has_any_permission(
            context.user, ANY_MODEL_ACTION
        ):
            msg = f"You don't have access to {model}."
            raise ToolError(msg)
        return schema.describe_model(found)

    def summarize(self, result):
        return result["model"]


# --- pages ------------------------------------------------------------------------


def _page_summary(page, user):
    return {
        "id": page.pk,
        "title": page.title,
        "type": schema.label(page.specific_class) if page.specific_class else None,
        "url_path": page.url_path,
        "live": page.live,
        "has_unpublished_changes": page.has_unpublished_changes,
        "locked": page.locked,
        "child_count": page.numchild,
        "parent_id": page.get_parent().pk if page.depth > 1 else None,
        "locale": page.locale.language_code if page.locale_id else None,
        "last_published_at": page.last_published_at.isoformat() if page.last_published_at else None,
        "last_edited_at": page.latest_revision_created_at.isoformat() if page.latest_revision_created_at else None,
        "edit_url": _edit_url(user, page),
    }


class SearchPages(Tool):
    name = "search_pages"
    label = _("Search pages")
    description = (
        "Find pages the user can see. Filter by text, page type, parent page (its direct children), "
        "status and language. Returns ids, titles, types, status and admin links. "
        "With no filters it lists the most recently edited pages."
    )
    input_schema = {
        "type": "object",
        "properties": {
            "query": {"type": "string", "description": "Words to look for in titles and content."},
            "page_type": {"type": "string", "description": 'A model label, e.g. "news.NewsPage".'},
            "parent_id": {"type": "integer", "description": "Only direct children of this page."},
            "status": {"type": "string", "enum": ["any", "live", "draft", "live_with_changes"]},
            "locale": {"type": "string", "description": 'A language code, e.g. "ar".'},
            "limit": {"type": "integer", "minimum": 1, "maximum": 50},
        },
        "additionalProperties": False,
    }

    def run(self, context, query="", page_type="", parent_id=None, status="any", locale="", limit=20):
        pages = schema.allowed_pages(PagePermissionPolicy().explorable_instances(context.user).exclude(depth=1))
        if page_type:
            model = schema.find_model(page_type)
            if model is None or not schema.is_page_model(model):
                msg = f"No page type called {page_type!r}."
                raise ToolError(msg)
            pages = pages.type(model)
        if parent_id is not None:
            parent = schema.allowed_pages(PagePermissionPolicy().explorable_instances(context.user))
            parent = parent.filter(pk=parent_id).first()
            if parent is None:
                msg = f"No page with id {parent_id} that you can see."
                raise ToolError(msg)
            pages = pages.child_of(parent)
        if status == "live":
            pages = pages.filter(live=True)
        elif status == "draft":
            pages = pages.filter(live=False)
        elif status == "live_with_changes":
            pages = pages.filter(live=True, has_unpublished_changes=True)
        if locale:
            pages = pages.filter(locale__language_code=locale)
        if query:
            ids = _search_ids(pages, query)
            pages = pages.filter(Q(pk__in=ids) | Q(title__icontains=query) | Q(slug__icontains=query))
        total = pages.count()
        pages = pages.order_by("-latest_revision_created_at", "path").select_related("locale")[: _limit(limit)]
        return {"total": total, "pages": [_page_summary(page, context.user) for page in pages]}

    def summarize(self, result):
        return found(result["total"])


class GetPage(Tool):
    name = "get_page"
    label = _("Read page")
    description = (
        "Everything about one page: its status, where it is, and the values of all its admin fields "
        "(the latest draft if it has unpublished changes, else what is live)."
    )
    input_schema = {
        "type": "object",
        "properties": {"page_id": {"type": "integer"}},
        "required": ["page_id"],
        "additionalProperties": False,
    }

    def run(self, context, page_id):
        page = schema.allowed_pages(PagePermissionPolicy().explorable_instances(context.user))
        page = page.filter(pk=page_id).first()
        if page is None:
            msg = f"No page with id {page_id} that you can see."
            raise ToolError(msg)
        info = _page_summary(page, context.user)
        perms = page.permissions_for_user(context.user)
        info["you_can"] = {
            "edit": perms.can_edit(),
            "publish": perms.can_publish(),
            "add_child_pages": perms.can_add_subpage(),
            "delete": perms.can_delete(),
        }
        info["workflow"] = getattr(page.get_workflow(), "name", None)
        if perms.can_edit() or perms.can_publish():
            info["fields"] = schema.serialize(page.get_latest_revision_as_object())
        elif page.live:
            # Like the admin: drafts are only for those who may edit or publish the page.
            info["fields"] = schema.serialize(page.specific)
        else:
            info["fields"] = {}
            info["note"] = "The page isn't live and you may not see its draft."
        return info

    def summarize(self, result):
        return result["title"]


# --- snippets ----------------------------------------------------------------------


def _snippet_models(user):
    return [
        m for m in schema.snippet_models() if ModelPermissionPolicy(m).user_has_any_permission(user, ANY_MODEL_ACTION)
    ]


def _snippet_model(user, name):
    model = schema.find_model(name)
    if model is None or schema.is_page_model(model) or model not in _snippet_models(user):
        msg = f"No snippet type called {name!r} that you can use. Use list_snippet_types."
        raise ToolError(msg)
    return model


class ListSnippetTypes(Tool):
    name = "list_snippet_types"
    label = _("List snippet types")
    description = "The snippet types (reusable content such as categories, people, footers) the user can work with."

    def is_available(self, context):
        return bool(_snippet_models(context.user))

    def run(self, context):
        return {
            "models": [
                {
                    "model": schema.label(model),
                    "name": str(model._meta.verbose_name),  # noqa: SLF001
                    "count": model.objects.count(),
                    "you_can": [
                        action
                        for action in ANY_MODEL_ACTION
                        if ModelPermissionPolicy(model).user_has_permission(context.user, action)
                    ],
                }
                for model in _snippet_models(context.user)
            ]
        }


class SearchSnippets(Tool):
    name = "search_snippets"
    label = _("Search snippets")
    description = "Find snippets of one type by text. Returns ids, titles and admin links."
    input_schema = {
        "type": "object",
        "properties": {
            "model": {"type": "string", "description": 'The snippet model label, e.g. "base.Person".'},
            "query": {"type": "string"},
            "limit": {"type": "integer", "minimum": 1, "maximum": 50},
        },
        "required": ["model"],
        "additionalProperties": False,
    }

    def is_available(self, context):
        return bool(_snippet_models(context.user))

    def run(self, context, model, query="", limit=20):
        snippet_model = _snippet_model(context.user, model)
        items = snippet_model.objects.all()
        if query:
            ids = _search_ids(items, query)
            text_fields = [
                f.name
                for f in snippet_model._meta.get_fields()  # noqa: SLF001
                if f.concrete and f.get_internal_type() in ("CharField", "SlugField")
            ][:4]
            condition = Q(pk__in=ids)
            for name in text_fields:
                condition |= Q(**{f"{name}__icontains": query})
            items = items.filter(condition)
        total = items.count()
        return {
            "total": total,
            "items": [
                {"id": item.pk, "title": str(item), "edit_url": _edit_url(context.user, item)}
                for item in items.order_by("-pk")[: _limit(limit)]
            ],
        }

    def summarize(self, result):
        return found(result["total"])


class GetSnippet(Tool):
    name = "get_snippet"
    label = _("Read snippet")
    description = "All admin field values of one snippet."
    input_schema = {
        "type": "object",
        "properties": {"model": {"type": "string"}, "id": {"type": "integer"}},
        "required": ["model", "id"],
        "additionalProperties": False,
    }

    def is_available(self, context):
        return bool(_snippet_models(context.user))

    def run(self, context, model, id):  # noqa: A002 - the argument the model sends
        snippet_model = _snippet_model(context.user, model)
        item = snippet_model.objects.filter(pk=id).first()
        if item is None:
            msg = f"No {model} with id {id}."
            raise ToolError(msg)
        if hasattr(item, "get_latest_revision_as_object"):
            item = item.get_latest_revision_as_object()
        return {
            "id": item.pk,
            "title": str(item),
            "live": getattr(item, "live", None),
            "edit_url": _edit_url(context.user, item),
            "fields": schema.serialize(item, snippet_model),
        }

    def summarize(self, result):
        return result["title"]


# --- images and documents ---------------------------------------------------------------


def _media_policy(kind):
    from wagtail.documents import get_document_model  # noqa: PLC0415
    from wagtail.images import get_image_model  # noqa: PLC0415

    model = get_image_model() if kind == "image" else get_document_model()
    try:
        from wagtail.permissions import policy_registry  # noqa: PLC0415 - Wagtail 7.1+
    except ImportError:
        if kind == "image":
            from wagtail.images.permissions import permission_policy  # noqa: PLC0415
        else:
            from wagtail.documents.permissions import permission_policy  # noqa: PLC0415
        return permission_policy
    return policy_registry.get_by_type(model)


class _SearchMedia(Tool):
    kind_name = ""
    input_schema = {
        "type": "object",
        "properties": {
            "query": {"type": "string"},
            "collection_id": {"type": "integer"},
            "tag": {"type": "string"},
            "limit": {"type": "integer", "minimum": 1, "maximum": 50},
        },
        "additionalProperties": False,
    }

    def is_available(self, context):
        return _media_policy(self.kind_name).user_has_any_permission(context.user, ["add", "change", "choose"])

    def run(self, context, query="", collection_id=None, tag="", limit=20):
        items = _media_policy(self.kind_name).instances_user_has_any_permission_for(context.user, ["choose", "change"])
        if collection_id:
            items = items.filter(collection_id=collection_id)
        if tag:
            items = items.filter(tags__name__iexact=tag)
        if query:
            ids = _search_ids(items, query)
            items = items.filter(Q(pk__in=ids) | Q(title__icontains=query))
        total = items.count()
        items = items.select_related("collection").order_by("-created_at")[: _limit(limit)]
        return {"total": total, "items": [self.describe(item, context) for item in items]}

    def describe(self, item, context):
        return {
            "id": item.pk,
            "title": item.title,
            "collection": item.collection.name,
            "tags": [tag.name for tag in item.tags.all()],
            "edit_url": _edit_url(context.user, item),
        }

    def summarize(self, result):
        return found(result["total"])


class SearchImages(_SearchMedia):
    name = "search_images"
    label = _("Search images")
    kind_name = "image"
    description = "Find images in the media library by title, collection or tag. Returns ids, sizes and tags."

    def describe(self, item, context):
        return {**super().describe(item, context), "width": item.width, "height": item.height}


class SearchDocuments(_SearchMedia):
    name = "search_documents"
    label = _("Search documents")
    kind_name = "document"
    description = "Find documents (PDFs and other files) by title, collection or tag."

    def describe(self, item, context):
        return {**super().describe(item, context), "file_extension": item.file_extension}


class ListCollections(Tool):
    name = "list_collections"
    label = _("List collections")
    description = (
        "The collections (folders) of the media library the user can add to or choose images and documents from."
    )

    def is_available(self, context):
        return any(
            _media_policy(kind).user_has_any_permission(context.user, ["add", "choose"])
            for kind in ("image", "document")
        )

    def run(self, context):
        ids = set()
        for kind in ("image", "document"):
            ids.update(
                _media_policy(kind)
                .collections_user_has_any_permission_for(context.user, ["add", "choose"])
                .values_list("pk", flat=True)
            )
        collections = Collection.objects.filter(pk__in=ids).order_by("path")
        return {
            "collections": [
                {"id": c.pk, "name": c.name, "depth": c.depth, "parent_id": c.get_parent().pk if c.depth > 1 else None}
                for c in collections
            ]
        }


# --- users and groups ----------------------------------------------------------------------


class ListUsers(Tool):
    name = "list_users"
    label = _("Search users")
    description = "Find admin users by name, username or email, or by group. Returns their groups and status."
    input_schema = {
        "type": "object",
        "properties": {
            "query": {"type": "string"},
            "group": {"type": "string", "description": "A group name."},
            "active": {"type": "boolean"},
            "limit": {"type": "integer", "minimum": 1, "maximum": 50},
        },
        "additionalProperties": False,
    }

    def is_available(self, context):
        return ModelPermissionPolicy(get_user_model()).user_has_any_permission(context.user, ANY_MODEL_ACTION)

    def run(self, context, query="", group="", active=None, limit=20):
        user_model = get_user_model()
        users = user_model.objects.all()
        if query:
            from .people import search_fields  # noqa: PLC0415

            fields = search_fields()
            condition = Q()
            for name in fields:
                condition |= Q(**{f"{name}__icontains": query})
            users = users.filter(condition)
        if group:
            users = users.filter(groups__name__iexact=group)
        if active is not None:
            users = users.filter(is_active=active)
        total = users.count()
        users = users.prefetch_related("groups").order_by(user_model.USERNAME_FIELD)[: _limit(limit)]
        return {
            "total": total,
            "users": [
                {
                    "id": user.pk,
                    "username": user.get_username(),
                    "name": display_name(user),
                    "email": getattr(user, "email", ""),
                    "is_active": user.is_active,
                    "is_superuser": user.is_superuser,
                    "groups": [g.name for g in user.groups.all()],
                    "last_login": user.last_login.isoformat() if user.last_login else None,
                }
                for user in users
            ],
        }

    def summarize(self, result):
        return found(result["total"])


class ListGroups(Tool):
    name = "list_groups"
    label = _("List groups")
    description = (
        "The user groups with what each may do: page permissions (on which part of the page tree), "
        "collection permissions (images, documents) and other model permissions."
    )

    def is_available(self, context):
        return ModelPermissionPolicy(Group).user_has_any_permission(context.user, ANY_MODEL_ACTION)

    def run(self, context):
        groups = []
        for group in Group.objects.order_by("name").prefetch_related("permissions__content_type"):
            page_permissions = {}
            for gpp in group.page_permissions.select_related("page", "permission"):
                page_permissions.setdefault(f"{gpp.page.title} (id {gpp.page_id})", []).append(gpp.permission.codename)
            collection_permissions = {}
            for gcp in group.collection_permissions.select_related("collection", "permission"):
                collection_permissions.setdefault(f"{gcp.collection.name} (id {gcp.collection_id})", []).append(
                    gcp.permission.codename
                )
            groups.append(
                {
                    "id": group.pk,
                    "name": group.name,
                    "users": group.user_set.count(),
                    "page_permissions": page_permissions,
                    "collection_permissions": collection_permissions,
                    "other_permissions": sorted(
                        f"{p.content_type.app_label}.{p.codename}" for p in group.permissions.all()
                    ),
                }
            )
        return {"groups": groups}


BUILTIN_TOOLS = [
    GetSiteOverview,
    DescribeModel,
    SearchPages,
    GetPage,
    ListSnippetTypes,
    SearchSnippets,
    GetSnippet,
    SearchImages,
    SearchDocuments,
    ListCollections,
    ListUsers,
    ListGroups,
]
