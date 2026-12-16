"""Bulk tools: one action on many items, found by a filter or given as ids.

The card freezes the exact list when it is made; confirming acts on those
items only, each checked again. Items the user may not change are listed as
skipped. Everything runs in one transaction: all or nothing.
"""

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.db.models import Q
from django.utils.dateparse import parse_date
from django.utils.translation import gettext as _
from django.utils.translation import gettext_lazy
from django.utils.translation import ngettext
from wagtail.actions.delete_page import DeletePageAction
from wagtail.actions.move_page import MovePageAction
from wagtail.actions.unpublish_page import UnpublishPageAction
from wagtail.log_actions import log
from wagtail.models import Collection
from wagtail.models import DraftStateMixin
from wagtail.models import LockableMixin
from wagtail.models import Page
from wagtail.models import RevisionMixin
from wagtail.models import Site
from wagtail.permission_policies import ModelPermissionPolicy
from wagtail.permission_policies.pages import PagePermissionPolicy

from . import content
from . import schema
from .base import Prepared
from .base import ToolError
from .base import WriteTool
from .deletes import deleted_key
from .deletes import page_impact
from .deletes import page_keys
from .deletes import permanent_warning
from .deletes import site_below
from .deletes import usages
from .deletes import used_in_rows
from .read import _media_policy
from .read import _snippet_model
from .read import _snippet_models

MAX_ITEMS = 200
MAX_DELETE = 50
SHOWN = 20


class BulkTool(WriteTool):
    """Subclasses say which items match, whether each may be changed, and how to change it."""

    actions = ()
    deleting = ("delete",)

    def queryset(self, context, arguments):
        raise NotImplementedError

    def skip_reason(self, context, obj, arguments):
        """Why ``obj`` can't be changed, or None."""
        return None

    def apply_item(self, context, obj, arguments):
        raise NotImplementedError

    def removed_count(self, items):
        return len(items)

    def deleted_keys(self, items):
        """``Prepared.deletes`` for deleting ``items``."""
        return [deleted_key(o) for o in items]

    def delete_impact(self, items):
        """``(rows, warnings)`` for deleting ``items``: where they are used."""
        return used_in_rows(*_usages(items)), []

    def frozen(self, context, obj, arguments):
        """What about ``obj`` the card is based on and must not change before it is confirmed; None if nothing."""
        return None

    def describe_action(self, arguments):
        return str(arguments["action"])

    def select(self, context, arguments):
        qs = self.queryset(context, arguments)
        if arguments.get("ids"):
            qs = qs.filter(pk__in=arguments["ids"])
        elif not arguments.get("filter"):
            msg = "Give `ids` or a `filter`."
            raise ToolError(msg)
        limit = MAX_DELETE if arguments["action"] in self.deleting else MAX_ITEMS
        items = list(qs[: limit + 1])
        if len(items) > limit:
            total = qs.count()
            msg = f"{total} items match; at most {limit} per card for this action. Narrow the filter."
            raise ToolError(msg)
        if not items:
            msg = "No items match."
            raise ToolError(msg)
        ok, skipped = [], []
        for obj in items:
            reason = self.skip_reason(context, obj, arguments)
            (skipped if reason else ok).append((obj, reason))
        if not ok:
            msg = "None of the matching items can be changed: " + "; ".join(f"{o}: {r}" for o, r in skipped[:5])
            raise ToolError(msg)
        return [o for o, _r in ok], skipped

    def prepare(self, context, **arguments):
        if arguments["action"] not in self.actions:
            msg = f"Unknown action {arguments['action']!r}; use one of {list(self.actions)}."
            raise ToolError(msg)
        items, skipped = self.select(context, arguments)
        deleting = arguments["action"] in self.deleting
        count = self.removed_count(items) if deleting else len(items)
        shown = ", ".join(str(o) for o in items[:SHOWN]) + (f" … (+{len(items) - SHOWN})" if len(items) > SHOWN else "")
        rows = [
            {"label": _("Action"), "value": self.describe_action(arguments), "assumed": False},
            {
                "label": _("Items"),
                "value": f"{len(items)}: {shown}",
                "assumed": False,
                **({"change": "remove"} if deleting else {}),
            },
        ]
        if deleting and count != len(items):
            rows.append(
                {"label": _("In all"), "value": _("%(count)s, with child pages") % {"count": count}, "assumed": False}
            )
        if skipped:
            reasons = "; ".join(f"{o} ({r})" for o, r in skipped[:10])
            rows.append({"label": _("Skipped"), "value": f"{len(skipped)}: {reasons}", "assumed": False})
        warnings = []
        if deleting:
            impact_rows, impact_warnings = self.delete_impact(items)
            rows += impact_rows
            warnings += [permanent_warning(), *impact_warnings]
        state = {"ids": sorted(o.pk for o in items)}
        frozen = {str(o.pk): self.frozen(context, o, arguments) for o in items}
        frozen = {pk: value for pk, value in frozen.items() if value is not None}
        if frozen:
            state["frozen"] = frozen
        return Prepared(
            title=ngettext("%(action)s: %(count)s item", "%(action)s: %(count)s items", len(items))
            % {"action": self.describe_action(arguments), "count": len(items)},
            rows=rows,
            warnings=warnings,
            state=state,
            danger=deleting,
            confirm_count=count if deleting else 0,
            deletes=self.deleted_keys(items) if deleting else [],
        )

    def apply(self, context, arguments, state):
        ids = state.get("ids") or []
        deleting = arguments["action"] in self.deleting
        items = list(self.queryset(context, arguments).filter(pk__in=ids))
        if len(items) != len(ids):
            raise ToolError(_("Some items changed or disappeared since this card was made. Ask the assistant again."))
        for obj in items:
            reason = self.skip_reason(context, obj, arguments)
            if reason:
                raise ToolError(_("“%(item)s” can no longer be changed: %(reason)s") % {"item": obj, "reason": reason})
            expected = (state.get("frozen") or {}).get(str(obj.pk))
            # A newer revision made by an earlier action of this card is the card's own.
            own = not deleting and context.changed_by_card(obj)
            if expected is not None and not own and self.frozen(context, obj, arguments) != expected:
                msg = _("“%(item)s” changed since this card was made. Ask the assistant again.") % {"item": obj}
                raise ToolError(msg)
        done = 0
        for obj in items:
            if self.apply_item(context, obj, arguments) is not False:
                done += 1
            if not deleting:
                context.mark_changed(obj)
        return {
            "summary": ngettext("%(action)s: done for %(count)s item.", "%(action)s: done for %(count)s items.", done)
            % {"action": self.describe_action(arguments), "count": done}
        }


def _with_descendants(pages):
    return [pk for p in pages for pk in [p.pk, *p.get_descendants().values_list("pk", flat=True)]]


def _usages(items):
    count, shown = 0, []
    for obj in items:
        c, s = usages(obj)
        count += c
        shown += s
    return count, shown


# Actions that publish the latest revision or save a new one on top of it.
REVISED = ("publish", "set_fields", "add_tags", "remove_tags")

SELECT_PROPERTIES = {
    "ids": {"type": "array", "items": {"type": "integer"}, "description": "Exact items; or use filter."},
}


def _tag_names(arguments):
    tags = arguments.get("tags") or []
    if not tags or not all(isinstance(t, str) for t in tags):
        raise ToolError("tags must be a non-empty list of tag names.")
    return tags


# --- pages ------------------------------------------------------------------------------------


class BulkPages(BulkTool):
    name = "bulk_pages"
    label = gettext_lazy("Change many pages")
    actions = ("publish", "unpublish", "move", "delete", "add_tags", "remove_tags", "set_fields")
    description = (
        "Prepare one action on many pages (up to 200; 50 for delete, child pages included). Pick them with "
        "`ids` or `filter`. Actions: publish, unpublish, move (new_parent_id), delete, add_tags / remove_tags "
        "(tags), set_fields (fields: simple field values, saved as new drafts). Pages the user may not change "
        "are skipped and listed."
    )
    input_schema = {
        "type": "object",
        "properties": {
            "action": {"type": "string", "enum": list(actions)},
            **SELECT_PROPERTIES,
            "filter": {
                "type": "object",
                "properties": {
                    "page_type": {"type": "string"},
                    "parent_id": {"type": "integer", "description": "Pages anywhere under this page."},
                    "status": {"type": "string", "enum": ["live", "draft", "live_with_changes"]},
                    "locale": {"type": "string"},
                    "query": {"type": "string"},
                    "published_before": {"type": "string", "description": "ISO date"},
                    "published_after": {"type": "string", "description": "ISO date"},
                },
                "additionalProperties": False,
            },
            "new_parent_id": {"type": "integer"},
            "tags": {"type": "array", "items": {"type": "string"}},
            "fields": {"type": "object"},
        },
        "required": ["action"],
        "additionalProperties": False,
    }

    def is_available(self, context):
        return PagePermissionPolicy().user_has_any_permission(context.user, ["change", "publish", "bulk_delete"])

    def queryset(self, context, arguments):
        pages = schema.allowed_pages(PagePermissionPolicy().explorable_instances(context.user).exclude(depth__lte=1))
        pages = pages.exclude(pk__in=Site.objects.values_list("root_page_id", flat=True))
        f = arguments.get("filter") or {}
        if f.get("page_type"):
            model = schema.find_model(f["page_type"])
            if model is None or not schema.is_page_model(model):
                raise ToolError(f"No page type called {f['page_type']!r}.")
            pages = pages.type(model)
        if f.get("parent_id"):
            parent = Page.objects.filter(pk=f["parent_id"]).first()
            if parent is None:
                raise ToolError(f"No page with id {f['parent_id']}.")
            pages = pages.descendant_of(parent)
        status = f.get("status")
        if status == "live":
            pages = pages.filter(live=True)
        elif status == "draft":
            pages = pages.filter(live=False)
        elif status == "live_with_changes":
            pages = pages.filter(live=True, has_unpublished_changes=True)
        if f.get("locale"):
            pages = pages.filter(locale__language_code=f["locale"])
        if f.get("query"):
            pages = pages.filter(Q(title__icontains=f["query"]) | Q(slug__icontains=f["query"]))
        for key, lookup in (("published_before", "lt"), ("published_after", "gte")):
            if f.get(key):
                day = parse_date(f[key])
                if day is None:
                    raise ToolError(f"{key} must be an ISO date, e.g. 2024-01-01.")
                pages = pages.filter(**{f"first_published_at__date__{lookup}": day})
        return pages.order_by("path").specific()

    def select(self, context, arguments):
        items, skipped = super().select(context, arguments)
        if arguments["action"] in ("delete", "move"):
            # A page deleted or moved with its parent needn't be listed twice; moving it after its
            # parent would also work on a stale place in the tree.
            paths = [p.path for p in items]
            items = [p for p in items if not any(p.path.startswith(other) and p.path != other for other in paths)]
        if arguments["action"] == "delete":
            if self.removed_count(items) > MAX_DELETE:
                raise ToolError(f"With their child pages that is more than {MAX_DELETE} pages; narrow the filter.")
        return items, skipped

    def removed_count(self, items):
        return sum(1 + p.get_descendants().count() for p in items)

    def deleted_keys(self, items):
        return page_keys(_with_descendants(items))

    def delete_impact(self, items):
        return page_impact(_with_descendants(items))

    def frozen(self, context, page, arguments):
        if arguments["action"] == "delete":
            # Its child pages are deleted with it: exactly those the card counted.
            return sorted(page.get_descendants().values_list("pk", flat=True))
        if arguments["action"] in REVISED:
            # The latest revision is what gets published or built on.
            return page.latest_revision_id or 0
        return None

    def describe_action(self, arguments):
        labels = {
            "publish": _("Publish"),
            "unpublish": _("Unpublish"),
            "move": _("Move"),
            "delete": _("Delete"),
            "add_tags": _("Add tags"),
            "remove_tags": _("Remove tags"),
            "set_fields": _("Change fields"),
        }
        return str(labels[arguments["action"]])

    def skip_reason(self, context, page, arguments):  # noqa: PLR0911
        perms = page.permissions_for_user(context.user)
        action = arguments["action"]
        lock = page.get_lock()
        if lock and lock.for_user(context.user):
            return _("locked")
        if action == "publish":
            if not perms.can_publish():
                return _("you may not publish it")
            if page.live and not page.has_unpublished_changes:
                return _("already live")
            if content.has_confirm_marker(schema.serialize(page.get_latest_revision_as_object())):
                return _("has [confirm: …] points")
        elif action == "unpublish":
            if not page.live:
                return _("not live")
            if not perms.can_unpublish():
                return _("you may not unpublish it")
        elif action == "move":
            target = schema.allowed_pages(Page.objects.all()).filter(pk=arguments.get("new_parent_id")).first()
            if target is None:
                raise ToolError("move needs new_parent_id.")
            if not perms.can_move_to(target) or not page.can_move_to(target):
                return _("can't go there")
        elif action == "delete":
            if not perms.can_delete():
                return _("you may not delete it")
            if site_below(page) is not None:
                return _("a site's home page is under it")
            if schema.hidden_pages(page.get_descendants()).exists():
                return _("has child pages the assistant may not use")
        else:
            if not perms.can_edit():
                return _("you may not edit it")
            if action in ("add_tags", "remove_tags"):
                _tag_names(arguments)
                if not hasattr(page, "tags"):
                    return _("has no tags")
            if action == "set_fields":
                errors = []
                content.set_fields(page.get_latest_revision_as_object(), arguments.get("fields") or {}, context, errors)
                if errors:
                    return "; ".join(errors[:2])
        return None

    def apply_item(self, context, page, arguments):
        action = arguments["action"]
        user = context.user
        if action == "publish":
            revision = page.latest_revision or page.save_revision(user=user)
            revision.publish(user=user, log_action=True)
        elif action == "unpublish":
            UnpublishPageAction(page, user=user).execute()
        elif action == "move":
            MovePageAction(page, Page.objects.get(pk=arguments["new_parent_id"]), pos="last-child", user=user).execute()
        elif action == "delete":
            DeletePageAction(page, user=user).execute()
        else:
            draft = page.get_latest_revision_as_object()
            if action == "set_fields":
                errors = []
                content.set_fields(draft, arguments.get("fields") or {}, context, errors)
                content.validate_instance(draft, errors, exclude=["live_revision", "latest_revision"])
                if errors:
                    raise ToolError(f"“{page.title}”: " + "; ".join(errors))
            else:
                current = {t.name for t in draft.tags.all()}
                tags = set(_tag_names(arguments))
                draft.tags.set(sorted(current | tags if action == "add_tags" else current - tags))
            draft.save_revision(user=user, log_action=True)
        return True


# --- snippets ----------------------------------------------------------------------------------


class BulkSnippets(BulkTool):
    name = "bulk_snippets"
    label = gettext_lazy("Change many snippets")
    actions = ("publish", "delete", "set_fields")
    description = (
        "Prepare one action on many snippets of one type (up to 200; 50 for delete): publish (types with "
        "drafts), delete, or set_fields (fields). Pick them with `ids` or `filter.query`."
    )
    input_schema = {
        "type": "object",
        "properties": {
            "model": {"type": "string"},
            "action": {"type": "string", "enum": list(actions)},
            **SELECT_PROPERTIES,
            "filter": {"type": "object", "properties": {"query": {"type": "string"}}, "additionalProperties": False},
            "fields": {"type": "object"},
        },
        "required": ["model", "action"],
        "additionalProperties": False,
    }

    def is_available(self, context):
        return bool(_snippet_models(context.user))

    def queryset(self, context, arguments):
        model = _snippet_model(context.user, arguments["model"])
        qs = model._default_manager.all()  # noqa: SLF001
        query = (arguments.get("filter") or {}).get("query")
        if query:
            text = [
                f.name
                for f in model._meta.get_fields()
                if getattr(f, "get_internal_type", lambda: "")() in ("CharField", "SlugField")
            ]  # noqa: SLF001
            condition = Q()
            for name in text[:4]:
                condition |= Q(**{f"{name}__icontains": query})
            qs = qs.filter(condition)
        return qs.order_by("pk")

    def describe_action(self, arguments):
        return str(
            {"publish": _("Publish"), "delete": _("Delete"), "set_fields": _("Change fields")}[arguments["action"]]
        )

    def frozen(self, context, obj, arguments):
        if arguments["action"] in REVISED and isinstance(obj, RevisionMixin):
            return obj.latest_revision_id or 0
        return None

    def skip_reason(self, context, obj, arguments):
        policy = ModelPermissionPolicy(type(obj))
        action = arguments["action"]
        lock = obj.get_lock() if isinstance(obj, LockableMixin) else None
        if lock and lock.for_user(context.user):
            return _("locked")
        if action == "publish":
            if not isinstance(obj, DraftStateMixin):
                return _("has no drafts")
            if not policy.user_has_permission(context.user, "publish"):
                return _("you may not publish it")
            if obj.live and not obj.has_unpublished_changes:
                return _("already live")
        elif action == "delete":
            if not policy.user_has_permission_for_instance(context.user, "delete", obj):
                return _("you may not delete it")
        elif not policy.user_has_permission_for_instance(context.user, "change", obj):
            return _("you may not edit it")
        return None

    def apply_item(self, context, obj, arguments):
        action = arguments["action"]
        if action == "publish":
            revision = obj.latest_revision or obj.save_revision(user=context.user)
            revision.publish(user=context.user, log_action=True)
        elif action == "delete":
            log(instance=obj, action="wagtail.delete", user=context.user)
            obj.delete()
        else:
            from .snippets import _finish  # noqa: PLC0415

            target = obj.get_latest_revision_as_object() if isinstance(obj, DraftStateMixin) else obj
            errors = []
            content.set_fields(target, arguments.get("fields") or {}, context, errors)
            content.validate_instance(target, errors, exclude=["latest_revision", "live_revision"])
            if errors:
                raise ToolError(f"“{obj}”: " + "; ".join(errors))
            mode = "draft" if isinstance(obj, DraftStateMixin) else "save"
            _finish(context, type(obj), target, mode, created=False)
        return True


# --- images and documents ------------------------------------------------------------------------


class BulkMedia(BulkTool):
    name = "bulk_media"
    label = gettext_lazy("Change many images or documents")
    actions = ("move", "add_tags", "remove_tags", "delete")
    description = (
        "Prepare one action on many images or documents (kind): move to collection_id, add_tags / remove_tags, "
        "or delete (up to 50). Pick them with `ids` or `filter` (query, collection_id, tag)."
    )
    input_schema = {
        "type": "object",
        "properties": {
            "kind": {"type": "string", "enum": ["image", "document"]},
            "action": {"type": "string", "enum": list(actions)},
            **SELECT_PROPERTIES,
            "filter": {
                "type": "object",
                "properties": {
                    "query": {"type": "string"},
                    "collection_id": {"type": "integer"},
                    "tag": {"type": "string"},
                },
                "additionalProperties": False,
            },
            "collection_id": {"type": "integer"},
            "tags": {"type": "array", "items": {"type": "string"}},
        },
        "required": ["kind", "action"],
        "additionalProperties": False,
    }

    def is_available(self, context):
        return any(
            _media_policy(k).user_has_any_permission(context.user, ["change", "delete"]) for k in ("image", "document")
        )

    def queryset(self, context, arguments):
        # Only items the user could see in the admin's listing or chooser are listed, even as skipped.
        qs = _media_policy(arguments["kind"]).instances_user_has_any_permission_for(
            context.user, ["change", "delete", "choose"]
        )
        f = arguments.get("filter") or {}
        if f.get("query"):
            qs = qs.filter(title__icontains=f["query"])
        if f.get("collection_id"):
            qs = qs.filter(collection_id=f["collection_id"])
        if f.get("tag"):
            qs = qs.filter(tags__name__iexact=f["tag"])
        return qs.order_by("pk").distinct()

    def describe_action(self, arguments):
        return str(
            {
                "move": _("Move to a collection"),
                "add_tags": _("Add tags"),
                "remove_tags": _("Remove tags"),
                "delete": _("Delete"),
            }[arguments["action"]]
        )

    def delete_impact(self, items):
        count, shown = _usages(items)
        warnings = [_("Pages and snippets that use them will show nothing in their place.")] if count else []
        return used_in_rows(count, shown), warnings

    def skip_reason(self, context, obj, arguments):
        policy = _media_policy(arguments["kind"])
        action = "delete" if arguments["action"] == "delete" else "change"
        if not policy.user_has_permission_for_instance(context.user, action, obj):
            return _("you may not change it") if action == "change" else _("you may not delete it")
        if arguments["action"] == "move":
            from .media import _target_collection  # noqa: PLC0415

            if not arguments.get("collection_id"):
                raise ToolError("move needs collection_id.")
            _target_collection(context, arguments["kind"], arguments["collection_id"])
        if arguments["action"] in ("add_tags", "remove_tags"):
            _tag_names(arguments)
        return None

    def apply_item(self, context, obj, arguments):
        action = arguments["action"]
        if action == "delete":
            log(instance=obj, action="wagtail.delete", user=context.user)
            obj.delete()
            return True
        if action == "move":
            obj.collection = Collection.objects.get(pk=arguments["collection_id"])
            obj.save()
        elif action == "add_tags":
            obj.tags.add(*_tag_names(arguments))
        else:
            obj.tags.remove(*_tag_names(arguments))
        log(instance=obj, action="wagtail.edit", user=context.user)
        return True


# --- users ---------------------------------------------------------------------------------------


class BulkUsers(BulkTool):
    name = "bulk_users"
    label = gettext_lazy("Change many users")
    actions = ("deactivate", "activate", "add_group", "remove_group")
    deleting = ()
    description = (
        "Prepare one action on many users: deactivate, activate, add_group or remove_group (group: a name). "
        "Pick them with `ids` or `filter` (query, group, active, last_login_before as an ISO date)."
    )
    input_schema = {
        "type": "object",
        "properties": {
            "action": {"type": "string", "enum": list(actions)},
            **SELECT_PROPERTIES,
            "filter": {
                "type": "object",
                "properties": {
                    "query": {"type": "string"},
                    "group": {"type": "string"},
                    "active": {"type": "boolean"},
                    "last_login_before": {"type": "string"},
                },
                "additionalProperties": False,
            },
            "group": {"type": "string"},
        },
        "required": ["action"],
        "additionalProperties": False,
    }

    def is_available(self, context):
        return ModelPermissionPolicy(get_user_model()).user_has_permission(context.user, "change")

    def queryset(self, context, arguments):
        users = get_user_model().objects.all()
        f = arguments.get("filter") or {}
        if f.get("query"):
            from .people import search_fields  # noqa: PLC0415

            condition = Q()
            for name in search_fields():
                condition |= Q(**{f"{name}__icontains": f["query"]})
            users = users.filter(condition)
        if f.get("group"):
            users = users.filter(groups__name__iexact=f["group"])
        if "active" in f:
            users = users.filter(is_active=f["active"])
        if f.get("last_login_before"):
            day = parse_date(f["last_login_before"])
            if day is None:
                raise ToolError("last_login_before must be an ISO date.")
            users = users.filter(Q(last_login__date__lt=day) | Q(last_login__isnull=True))
        return users.order_by("pk").distinct()

    def group(self, arguments):
        group = Group.objects.filter(name__iexact=arguments.get("group") or "").first()
        if group is None:
            raise ToolError(f"No group {arguments.get('group')!r}.")
        return group

    def describe_action(self, arguments):
        labels = {
            "deactivate": _("Deactivate"),
            "activate": _("Activate"),
            "add_group": _("Add to “%(group)s”"),
            "remove_group": _("Remove from “%(group)s”"),
        }
        label = str(labels[arguments["action"]])
        if arguments["action"] in ("add_group", "remove_group"):
            label = label % {"group": arguments.get("group", "")}
        return label

    def skip_reason(self, context, user, arguments):
        actor = context.user
        if user.pk == actor.pk:
            return _("that's you")
        if user.is_superuser and not actor.is_superuser:
            return _("a superuser")
        if arguments["action"] == "add_group" and not actor.is_superuser:
            from .groups import check_can_grant  # noqa: PLC0415
            from .groups import group_grants  # noqa: PLC0415

            check_can_grant(actor, group_grants(self.group(arguments)), "add people to this group, a group")
        if arguments["action"] in ("add_group", "remove_group"):
            self.group(arguments)
        return None

    def apply_item(self, context, user, arguments):
        action = arguments["action"]
        if action in ("deactivate", "activate"):
            user.is_active = action == "activate"
            user.save(update_fields=["is_active"])
        elif action == "add_group":
            user.groups.add(self.group(arguments))
        else:
            user.groups.remove(self.group(arguments))
        log(instance=user, action="wagtail.edit", user=context.user)
        return True


BULK_TOOLS = [BulkPages, BulkSnippets, BulkMedia, BulkUsers]
