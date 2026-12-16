"""Tools that delete. Wagtail has no recycle bin, so every card shows the full impact,
suggests a gentler option when there is one, and needs the user to type the number of
items before it can be confirmed."""

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.utils.translation import gettext as _
from django.utils.translation import gettext_lazy
from django.utils.translation import ngettext
from wagtail.actions.delete_page import DeletePageAction
from wagtail.documents import get_document_model
from wagtail.images import get_image_model
from wagtail.log_actions import log
from wagtail.models import LockableMixin
from wagtail.models import Page
from wagtail.models import ReferenceIndex
from wagtail.models import Site
from wagtail.permission_policies import ModelPermissionPolicy

from .base import Prepared
from .base import ToolError
from .base import WriteTool
from .read import _media_policy
from .read import _snippet_model
from .read import _snippet_models

MAX_DELETE = 50
SHOWN_USAGES = 5


def usages(obj, exclude_ids=()):
    """``(count, [labels])`` of the places that use ``obj``, from Wagtail's reference index."""
    try:
        groups = ReferenceIndex.get_grouped_references_to(obj)
    except Exception:  # noqa: BLE001 - a model the index doesn't track
        return 0, []
    sources = []
    for source, references in groups:
        if isinstance(source, Page) and source.pk in exclude_ids:
            continue  # used only inside what is being deleted anyway
        fields = ", ".join(sorted({str(r.describe_source_field()) for r in references})[:3])
        sources.append(f"{source} ({fields})" if fields else str(source))
    return len(sources), sources[:SHOWN_USAGES]


def usage_rows(obj, exclude_ids=()):
    return used_in_rows(*usages(obj, exclude_ids))


def used_in_rows(count, shown):
    """The "Used in" row of a card, from ``usages``."""
    if not count:
        return [{"label": _("Used in"), "value": _("Nowhere"), "assumed": False}]
    shown = shown[:SHOWN_USAGES]
    more = count - len(shown)
    value = "; ".join(shown) + (" " + _("and %(count)s more") % {"count": more} if more > 0 else "")
    return [{"label": _("Used in"), "value": value, "assumed": False, "change": "remove"}]


def page_impact(ids):
    """``(rows, warnings)`` for deleting the pages ``ids``, child pages included: where they are used, which
    are live, and their aliases."""
    pages = list(Page.objects.filter(pk__in=ids).order_by("path").specific())
    count, shown = 0, []
    for target in pages:
        c, s = usages(target, exclude_ids=ids)
        count += c
        shown += s
    warnings = []
    live = [p for p in pages if p.live]
    if live:
        warnings.append(
            ngettext(
                "%(count)s of these pages is live. To take it offline but keep it, unpublish it instead.",
                "%(count)s of these pages are live. To take them offline but keep them, unpublish instead.",
                len(live),
            )
            % {"count": len(live)}
        )
    if count:
        warnings.append(_("Links to these pages from elsewhere will break."))
    aliases = alias_warning(ids)
    if aliases:
        warnings.append(aliases)
    return used_in_rows(count, shown), warnings


def deleted_key(obj):
    """How ``Prepared.deletes`` names ``obj``; a page by its id, whatever its type."""
    model = Page if isinstance(obj, Page) else type(obj)
    return f"{model._meta.label_lower}:{obj.pk}"  # noqa: SLF001


def page_keys(ids):
    return [f"{Page._meta.label_lower}:{pk}" for pk in ids]  # noqa: SLF001


def site_below(page):
    """A site whose home page is under ``page``: deleting ``page`` would delete that site too."""
    return Site.objects.filter(root_page__path__startswith=page.path, root_page__depth__gt=page.depth).first()


def alias_warning(ids):
    """Wagtail keeps the aliases of a deleted page as ordinary pages; say so, or None if there are none."""
    aliases = Page.objects.filter(alias_of_id__in=ids).exclude(pk__in=ids)
    count = aliases.count()
    if not count:
        return None
    titles = ", ".join(aliases.values_list("title", flat=True)[:SHOWN_USAGES]) + ("…" if count > SHOWN_USAGES else "")
    return ngettext(
        "%(count)s alias (%(titles)s) is not deleted: it becomes an ordinary page and stays live if it is live.",
        "%(count)s aliases (%(titles)s) are not deleted: they become ordinary pages and stay live if they are live.",
        count,
    ) % {"count": count, "titles": titles}


def permanent_warning():
    return _("Deleting is permanent: Wagtail has no recycle bin.")


# --- pages -----------------------------------------------------------------------------------


class DeletePage(WriteTool):
    name = "delete_page"
    label = gettext_lazy("Delete page")
    description = (
        "Prepare deleting a page together with all its child pages (at most 50 pages in all). The user "
        "sees where they are used and must type the number of pages to confirm. If the user only wants "
        "a page offline, use unpublish_page instead."
    )
    input_schema = {
        "type": "object",
        "properties": {"page_id": {"type": "integer"}},
        "required": ["page_id"],
        "additionalProperties": False,
    }

    def is_available(self, context):
        from wagtail.permission_policies.pages import PagePermissionPolicy  # noqa: PLC0415

        # Deleting comes from owning pages (add) or editing and publishing them (change, publish).
        return PagePermissionPolicy().user_has_any_permission(context.user, ["add", "change", "publish", "bulk_delete"])

    def check(self, context, arguments):
        from .pages import _check_lock  # noqa: PLC0415
        from .pages import _page  # noqa: PLC0415
        from .pages import refuse_hidden_below  # noqa: PLC0415

        page = _page(context, arguments["page_id"])
        if page.depth <= 1 or Site.objects.filter(root_page=page).exists():
            msg = f"“{page.title}” is a site's home page and can't be deleted here."
            raise ToolError(msg)
        site = site_below(page)
        if site is not None:
            msg = (
                f"“{page.title}” contains the home page of the site “{site}”, which would be deleted with it; "
                "it can't be deleted here."
            )
            raise ToolError(msg)
        if not page.permissions_for_user(context.user).can_delete():
            msg = f"You may not delete “{page.title}” (or one of its child pages)."
            raise ToolError(msg)
        _check_lock(context, page)
        refuse_hidden_below(page, "deleted")
        ids = [page.pk, *page.get_descendants().values_list("pk", flat=True)]
        if len(ids) > MAX_DELETE:
            msg = f"“{page.title}” has {len(ids) - 1} child pages; at most {MAX_DELETE} pages can be deleted per card."
            raise ToolError(msg)
        return page, ids

    def prepare(self, context, **arguments):
        page, ids = self.check(context, arguments)
        descendants = page.get_descendants()
        rows = [{"label": _("Page"), "value": f"{page.title} ({page.url_path})", "assumed": False}]
        if len(ids) > 1:
            titles = ", ".join(descendants.values_list("title", flat=True)[:10])
            rows.append(
                {
                    "label": _("With its child pages"),
                    "value": f"{len(ids) - 1}: {titles}" + ("…" if len(ids) > 11 else ""),
                    "assumed": False,
                    "change": "remove",
                }
            )
        impact_rows, impact_warnings = page_impact(ids)
        rows += impact_rows
        warnings = [permanent_warning(), *impact_warnings]
        translations = page.get_translations().count() if hasattr(page, "get_translations") else 0
        if translations:
            warnings.append(
                ngettext(
                    "Its %(count)s translation is not deleted.",
                    "Its %(count)s translations are not deleted.",
                    translations,
                )
                % {"count": translations}
            )
        return Prepared(
            title=_("Delete “%(title)s”") % {"title": page.title},
            rows=rows,
            warnings=warnings,
            state={"ids": sorted(ids)},
            danger=True,
            confirm_count=len(ids),
            deletes=page_keys(ids),
        )

    def apply(self, context, arguments, state):
        page, ids = self.check(context, arguments)
        if sorted(ids) != state.get("ids"):
            raise ToolError(_("The pages changed since this card was made. Ask the assistant again."))
        title = page.title
        DeletePageAction(page, user=context.user).execute()
        if len(ids) > 1:
            summary = ngettext(
                "Deleted “%(title)s” and its %(count)s child page.",
                "Deleted “%(title)s” and its %(count)s child pages.",
                len(ids) - 1,
            ) % {"title": title, "count": len(ids) - 1}
        else:
            summary = _("Deleted “%(title)s”.") % {"title": title}
        return {"summary": summary}


# --- other objects ------------------------------------------------------------------------------


class _DeleteObject(WriteTool):
    """Delete one object: subclasses find it and check who may delete it."""

    def find(self, context, arguments):
        raise NotImplementedError

    def extra(self, context, obj):
        """More rows and warnings: ``(rows, warnings)``."""
        return [], []

    def prepare(self, context, **arguments):
        obj = self.find(context, arguments)
        rows = [{"label": _("Delete"), "value": str(obj), "assumed": False, "change": "remove"}, *usage_rows(obj)]
        extra_rows, warnings = self.extra(context, obj)
        return Prepared(
            title=_("Delete “%(title)s”") % {"title": obj},
            rows=rows + extra_rows,
            warnings=[permanent_warning(), *warnings],
            danger=True,
            confirm_count=1,
            deletes=[deleted_key(obj)],
        )

    def apply(self, context, arguments, state):
        obj = self.find(context, arguments)
        title = str(obj)
        log(instance=obj, action="wagtail.delete", user=context.user)
        obj.delete()
        return {"summary": _("Deleted “%(title)s”.") % {"title": title}}


class DeleteSnippet(_DeleteObject):
    name = "delete_snippet"
    label = gettext_lazy("Delete snippet")
    description = "Prepare deleting a snippet. The user sees where it is used and must type 1 to confirm."
    input_schema = {
        "type": "object",
        "properties": {"model": {"type": "string"}, "id": {"type": "integer"}},
        "required": ["model", "id"],
        "additionalProperties": False,
    }

    def is_available(self, context):
        return any(
            ModelPermissionPolicy(m).user_has_permission(context.user, "delete") for m in _snippet_models(context.user)
        )

    def find(self, context, arguments):
        model = _snippet_model(context.user, arguments["model"])
        obj = model._default_manager.filter(pk=arguments["id"]).first()  # noqa: SLF001
        if obj is None or not ModelPermissionPolicy(model).user_has_permission_for_instance(
            context.user, "delete", obj
        ):
            msg = f"No {arguments['model']} with id {arguments['id']} that you may delete."
            raise ToolError(msg)
        if isinstance(obj, LockableMixin):
            lock = obj.get_lock()
            if lock and lock.for_user(context.user):
                raise ToolError(f"“{obj}” is locked.")
        return obj


class _DeleteMedia(_DeleteObject):
    media = ""
    input_schema = {
        "type": "object",
        "properties": {"id": {"type": "integer"}},
        "required": ["id"],
        "additionalProperties": False,
    }

    def is_available(self, context):
        return _media_policy(self.media).user_has_permission(context.user, "delete")

    def find(self, context, arguments):
        model = get_image_model() if self.media == "image" else get_document_model()
        obj = model.objects.filter(pk=arguments["id"]).first()
        if obj is None or not _media_policy(self.media).user_has_permission_for_instance(context.user, "delete", obj):
            msg = f"No {self.media} with id {arguments['id']} that you may delete."
            raise ToolError(msg)
        return obj

    def extra(self, context, obj):
        count, _shown = usages(obj)
        return [], [_("Pages and snippets that use it will show nothing in its place.")] if count else []


class DeleteImage(_DeleteMedia):
    name = "delete_image"
    label = gettext_lazy("Delete image")
    media = "image"
    description = "Prepare deleting an image from the media library. The user sees where it is used."


class DeleteDocument(_DeleteMedia):
    name = "delete_document"
    label = gettext_lazy("Delete document")
    media = "document"
    description = "Prepare deleting a document. The user sees where it is used."


class DeleteCollection(_DeleteObject):
    name = "delete_collection"
    label = gettext_lazy("Delete collection")
    description = "Prepare deleting an empty collection (no images, documents or child collections)."
    input_schema = {
        "type": "object",
        "properties": {"collection_id": {"type": "integer"}},
        "required": ["collection_id"],
        "additionalProperties": False,
    }

    def is_available(self, context):
        from .media import _collection_policy  # noqa: PLC0415

        return _collection_policy().user_has_permission(context.user, "delete")

    def find(self, context, arguments):
        from .media import _collection_policy  # noqa: PLC0415

        collection = (
            _collection_policy()
            .instances_user_has_permission_for(context.user, "delete")
            .filter(pk=arguments["collection_id"])
            .exclude(depth=1)
            .first()
        )
        if collection is None:
            msg = f"No collection {arguments['collection_id']} that you may delete."
            raise ToolError(msg)
        if (
            collection.get_descendants().exists()
            or get_image_model().objects.filter(collection=collection).exists()
            or get_document_model().objects.filter(collection=collection).exists()
        ):
            msg = f"“{collection.name}” isn't empty: move or delete its images, documents and child collections first."
            raise ToolError(msg)
        return collection


class DeleteRedirect(_DeleteObject):
    name = "delete_redirect"
    label = gettext_lazy("Delete redirect")
    description = "Prepare deleting a redirect."
    input_schema = {
        "type": "object",
        "properties": {"id": {"type": "integer"}},
        "required": ["id"],
        "additionalProperties": False,
    }

    def is_available(self, context):
        from .redirects import _allowed  # noqa: PLC0415

        return _allowed(context, "delete")

    def find(self, context, arguments):
        from .redirects import redirect_model  # noqa: PLC0415

        obj = redirect_model().objects.filter(pk=arguments["id"]).first()
        if obj is None:
            msg = f"No redirect with id {arguments['id']}."
            raise ToolError(msg)
        return obj


class DeleteGroup(_DeleteObject):
    name = "delete_group"
    label = gettext_lazy("Delete group")
    description = "Prepare deleting a user group; its members lose the group's permissions."
    input_schema = {
        "type": "object",
        "properties": {"group_id": {"type": "integer"}},
        "required": ["group_id"],
        "additionalProperties": False,
    }

    def is_available(self, context):
        return ModelPermissionPolicy(Group).user_has_permission(context.user, "delete")

    def find(self, context, arguments):
        group = Group.objects.filter(pk=arguments["group_id"]).first()
        if group is None:
            msg = f"No group with id {arguments['group_id']}."
            raise ToolError(msg)
        if not context.user.is_superuser and context.user.groups.filter(pk=group.pk).exists():
            msg = "You can't delete a group you belong to; ask another administrator."
            raise ToolError(msg)
        return group

    def extra(self, context, obj):
        members = obj.user_set.count()
        if not members:
            return [], []
        return [{"label": _("Members"), "value": str(members), "assumed": False, "change": "remove"}], [
            ngettext(
                "Its %(count)s member loses what the group allowed them to do.",
                "Its %(count)s members lose what the group allowed them to do.",
                members,
            )
            % {"count": members}
        ]


class DeleteUser(_DeleteObject):
    name = "delete_user"
    label = gettext_lazy("Delete user")
    description = (
        "Prepare deleting a user account. Prefer edit_user with is_active=false (deactivate): it keeps "
        "their history and authorship. Delete only when the user asks for deletion."
    )
    input_schema = {
        "type": "object",
        "properties": {"user_id": {"type": "integer"}},
        "required": ["user_id"],
        "additionalProperties": False,
    }

    def is_available(self, context):
        return ModelPermissionPolicy(get_user_model()).user_has_permission(context.user, "delete")

    def find(self, context, arguments):
        target = get_user_model().objects.filter(pk=arguments["user_id"]).first()
        if target is None:
            msg = f"No user with id {arguments['user_id']}."
            raise ToolError(msg)
        if target.pk == context.user.pk:
            msg = "You can't delete yourself."
            raise ToolError(msg)
        if target.is_superuser and not context.user.is_superuser:
            msg = "Only superusers can delete a superuser."
            raise ToolError(msg)
        return target

    def extra(self, context, obj):
        owned = Page.objects.filter(owner=obj).count()
        warnings = [
            _(
                "Deactivating the account instead keeps their history and authorship. "
                "Ask the assistant to deactivate them."
            )
        ]
        rows = []
        if owned:
            rows.append(
                {
                    "label": _("Owns"),
                    "value": ngettext("%(count)s page", "%(count)s pages", owned) % {"count": owned},
                    "assumed": False,
                }
            )
            warnings.append(
                ngettext("Their %(count)s page will have no owner.", "Their %(count)s pages will have no owner.", owned)
                % {"count": owned}
            )
        return rows, warnings


DELETE_TOOLS = [
    DeletePage,
    DeleteSnippet,
    DeleteImage,
    DeleteDocument,
    DeleteCollection,
    DeleteRedirect,
    DeleteGroup,
    DeleteUser,
]
