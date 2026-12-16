"""Tools for user groups and their permissions.

A non-superuser may grant only permissions they hold themselves: on pages,
collections and models. This is stricter than the group editor, on purpose:
the arguments are written by a model.
"""

from django.contrib.auth.models import Group
from django.contrib.auth.models import Permission
from django.utils.translation import gettext as _
from django.utils.translation import gettext_lazy
from django.utils.translation import ngettext
from wagtail import hooks
from wagtail.log_actions import log
from wagtail.models import Collection
from wagtail.models import GroupApprovalTask
from wagtail.models import GroupCollectionPermission
from wagtail.models import GroupPagePermission
from wagtail.models import Page
from wagtail.permission_policies import ModelPermissionPolicy
from wagtail.permission_policies.pages import PagePermissionPolicy

from .base import Prepared
from .base import Tool
from .base import ToolError
from .base import WriteTool
from .read import _media_policy

PAGE_ACTIONS = ["add", "change", "publish", "bulk_delete", "lock", "unlock"]
COLLECTION_ACTIONS = ["add", "change", "choose", "delete"]
COLLECTION_APPS = {"image": "wagtailimages", "document": "wagtaildocs"}
ADMIN_ACCESS = "wagtailadmin.access_admin"


def group_policy():
    return ModelPermissionPolicy(Group)


def model_permissions():
    """``{"app.codename": Permission}`` the group editor offers, other than page and collection ones."""
    found = {}
    for hook in hooks.get_hooks("register_permissions"):
        for permission in hook().select_related("content_type"):
            label = f"{permission.content_type.app_label}.{permission.codename}"
            if permission.content_type.app_label in ("wagtailimages", "wagtaildocs") and any(
                permission.codename == f"{a}_{k}" for a in COLLECTION_ACTIONS for k in COLLECTION_APPS
            ):
                continue
            found[label] = permission
    admin = Permission.objects.filter(content_type__app_label="wagtailadmin", codename="access_admin").first()
    if admin:
        found[ADMIN_ACCESS] = admin
    return found


# --- grants: ("page", page_id, action) / ("collection", kind, collection_id, action) / ("model", label) ----
# Groups can also hold ("collection_other", label, collection_id), a collection permission of another app
# (e.g. managing collections), and ("approver", task_id), approving in a workflow task. These are never
# granted by the tools, but adding someone to such a group hands them out.


def parse_grants(spec, path):
    """Grants from tool arguments ``{page_permissions, collection_permissions, model_permissions}``."""
    grants, errors = set(), []
    for i, item in enumerate(spec.get("page_permissions") or []):
        page = Page.objects.filter(pk=item.get("page_id")).first()
        if page is None:
            errors.append(f"{path}.page_permissions[{i}]: no page with id {item.get('page_id')}")
            continue
        for action in item.get("permissions") or []:
            if action not in PAGE_ACTIONS:
                errors.append(f"{path}.page_permissions[{i}]: unknown permission {action!r}; use {PAGE_ACTIONS}")
            else:
                grants.add(("page", page.pk, action))
    for i, item in enumerate(spec.get("collection_permissions") or []):
        collection = Collection.objects.filter(pk=item.get("collection_id")).first()
        kind = item.get("kind")
        if collection is None:
            errors.append(f"{path}.collection_permissions[{i}]: no collection with id {item.get('collection_id')}")
            continue
        if kind not in COLLECTION_APPS:
            errors.append(f"{path}.collection_permissions[{i}]: kind must be image or document")
            continue
        for action in item.get("permissions") or []:
            if action not in COLLECTION_ACTIONS:
                errors.append(
                    f"{path}.collection_permissions[{i}]: unknown permission {action!r}; use {COLLECTION_ACTIONS}"
                )
            else:
                grants.add(("collection", kind, collection.pk, action))
    offered = model_permissions()
    for label in spec.get("model_permissions") or []:
        if label not in offered:
            errors.append(
                f"{path}.model_permissions: {label!r} is not a permission groups can be given; see list_permissions"
            )
        else:
            grants.add(("model", label))
    if errors:
        raise ToolError("The permissions have problems:\n- " + "\n- ".join(errors))
    return grants


def group_grants(group):
    grants = set()
    for gpp in GroupPagePermission.objects.filter(group=group).select_related("permission"):
        grants.add(("page", gpp.page_id, gpp.permission.codename.removesuffix("_page")))
    for gcp in GroupCollectionPermission.objects.filter(group=group).select_related("permission__content_type"):
        app = gcp.permission.content_type.app_label
        kind = next((k for k, a in COLLECTION_APPS.items() if a == app), None)
        if kind:
            grants.add(("collection", kind, gcp.collection_id, gcp.permission.codename.rsplit("_", 1)[0]))
        else:
            grants.add(("collection_other", f"{app}.{gcp.permission.codename}", gcp.collection_id))
    for task in GroupApprovalTask.objects.filter(groups=group, active=True):
        grants.add(("approver", task.pk))
    for permission in group.permissions.select_related("content_type"):
        grants.add(("model", f"{permission.content_type.app_label}.{permission.codename}"))
    return grants


def holds(user, grant):
    """Does ``user`` hold ``grant`` themselves?"""
    if user.is_superuser:
        return True
    if grant[0] == "model":
        return user.has_perm(grant[1])
    if grant[0] == "page":
        page = Page.objects.filter(pk=grant[1]).first()
        return page is not None and PagePermissionPolicy().user_has_permission_for_instance(user, grant[2], page)
    if grant[0] == "collection_other":
        collection = Collection.objects.filter(pk=grant[2]).first()
        app, codename = grant[1].split(".", 1)
        return (
            collection is not None
            and GroupCollectionPermission.objects.filter(
                group__in=user.groups.all(),
                collection__in=collection.get_ancestors(inclusive=True),
                permission__content_type__app_label=app,
                permission__codename=codename,
            ).exists()
        )
    if grant[0] == "approver":
        return GroupApprovalTask.objects.filter(pk=grant[1], groups__in=user.groups.all()).exists()
    _kind, kind, collection_id, action = grant
    return _media_policy(kind).collections_user_has_permission_for(user, action).filter(pk=collection_id).exists()


def check_can_grant(user, grants, what):
    missing = [describe(g) for g in sorted(grants, key=str) if not holds(user, g)]
    if missing:
        msg = f"You can only {what} with permissions you hold yourself. You don't hold: " + "; ".join(missing)
        raise ToolError(msg)


ACTION_LABELS = {
    "add": gettext_lazy("Add"),
    "change": gettext_lazy("Edit"),
    "publish": gettext_lazy("Publish"),
    "bulk_delete": gettext_lazy("Bulk delete"),
    "lock": gettext_lazy("Lock"),
    "unlock": gettext_lazy("Unlock"),
    "choose": gettext_lazy("Choose"),
    "delete": gettext_lazy("Delete"),
}
KIND_LABELS = {"image": gettext_lazy("images"), "document": gettext_lazy("documents")}


def describe(grant):
    if grant[0] == "model":
        return _("Admin access") if grant[1] == ADMIN_ACCESS else grant[1]
    if grant[0] == "page":
        page = Page.objects.filter(pk=grant[1]).first()
        return _("%(action)s: pages under “%(page)s”") % {
            "action": ACTION_LABELS[grant[2]],
            "page": page.title if page else grant[1],
        }
    if grant[0] == "collection_other":
        collection = Collection.objects.filter(pk=grant[2]).first()
        return _("%(permission)s in “%(collection)s”") % {
            "permission": grant[1],
            "collection": collection.name if collection else grant[2],
        }
    if grant[0] == "approver":
        task = GroupApprovalTask.objects.filter(pk=grant[1]).first()
        return _("Approve in the workflow task “%(task)s”") % {"task": task.name if task else grant[1]}
    collection = Collection.objects.filter(pk=grant[2]).first()
    return _("%(action)s: %(kind)s in “%(collection)s”") % {
        "action": ACTION_LABELS[grant[3]],
        "kind": KIND_LABELS[grant[1]],
        "collection": collection.name if collection else grant[2],
    }


def apply_grants(group, add, remove):
    for grant in add:
        if grant[0] == "page":
            permission = Permission.objects.get(content_type__app_label="wagtailcore", codename=f"{grant[2]}_page")
            GroupPagePermission.objects.get_or_create(group=group, page_id=grant[1], permission=permission)
        elif grant[0] == "collection":
            permission = Permission.objects.get(
                content_type__app_label=COLLECTION_APPS[grant[1]], codename=f"{grant[3]}_{grant[1]}"
            )
            GroupCollectionPermission.objects.get_or_create(group=group, collection_id=grant[2], permission=permission)
        else:
            app, codename = grant[1].split(".", 1)
            group.permissions.add(Permission.objects.get(content_type__app_label=app, codename=codename))
    for grant in remove:
        if grant[0] == "page":
            GroupPagePermission.objects.filter(
                group=group, page_id=grant[1], permission__codename=f"{grant[2]}_page"
            ).delete()
        elif grant[0] == "collection":
            GroupCollectionPermission.objects.filter(
                group=group,
                collection_id=grant[2],
                permission__content_type__app_label=COLLECTION_APPS[grant[1]],
                permission__codename=f"{grant[3]}_{grant[1]}",
            ).delete()
        else:
            app, codename = grant[1].split(".", 1)
            group.permissions.remove(*Permission.objects.filter(content_type__app_label=app, codename=codename))


def diff_rows(add, remove):
    rows = [{"label": "+", "value": describe(g), "assumed": False, "change": "add"} for g in sorted(add, key=str)]
    rows += [
        {"label": "−", "value": describe(g), "assumed": False, "change": "remove"} for g in sorted(remove, key=str)
    ]
    return rows


GRANT_PROPERTIES = {
    "page_permissions": {
        "type": "array",
        "items": {
            "type": "object",
            "properties": {
                "page_id": {"type": "integer"},
                "permissions": {"type": "array", "items": {"type": "string", "enum": PAGE_ACTIONS}},
            },
            "required": ["page_id", "permissions"],
        },
        "description": "Permissions on a page and everything under it.",
    },
    "collection_permissions": {
        "type": "array",
        "items": {
            "type": "object",
            "properties": {
                "collection_id": {"type": "integer"},
                "kind": {"type": "string", "enum": ["image", "document"]},
                "permissions": {"type": "array", "items": {"type": "string", "enum": COLLECTION_ACTIONS}},
            },
            "required": ["collection_id", "kind", "permissions"],
        },
    },
    "model_permissions": {
        "type": "array",
        "items": {"type": "string"},
        "description": 'Labels from list_permissions, e.g. "testapp.add_category".',
    },
}


class ListPermissions(Tool):
    name = "list_permissions"
    label = gettext_lazy("List permissions")
    description = (
        "The permissions a group can be given: page permissions (on a page and its children), image and "
        "document permissions (on a collection), and the other model permissions, with their labels."
    )

    def is_available(self, context):
        return group_policy().user_has_any_permission(context.user, ["add", "change"])

    def run(self, context):
        return {
            "page_permissions": PAGE_ACTIONS,
            "collection_permissions": {"kinds": list(COLLECTION_APPS), "permissions": COLLECTION_ACTIONS},
            "model_permissions": [
                {"label": label, "name": str(p.name), "you_hold": holds(context.user, ("model", label))}
                for label, p in sorted(model_permissions().items())
            ],
            "note": "Unless the user is a superuser, they can only grant permissions they hold themselves.",
        }

    def summarize(self, result):
        count = len(result["model_permissions"])
        return ngettext("%(count)s permission", "%(count)s permissions", count) % {"count": count}


def _name(value):
    """A group name trimmed like the admin's group form does; it can't be blank."""
    name = value.strip()
    if not name:
        msg = "The group name can't be blank."
        raise ToolError(msg)
    return name


class CreateGroup(WriteTool):
    name = "create_group"
    label = gettext_lazy("Create group")
    description = "Prepare a new user group with its permissions (see list_permissions)."
    input_schema = {
        "type": "object",
        "properties": {
            "name": {"type": "string", "maxLength": 150},
            "admin_access": {"type": "boolean", "description": "May log in to the Wagtail admin (default true)."},
            **GRANT_PROPERTIES,
        },
        "required": ["name"],
        "additionalProperties": False,
    }

    def is_available(self, context):
        return group_policy().user_has_permission(context.user, "add")

    def check(self, context, arguments):
        name = _name(arguments["name"])
        if Group.objects.filter(name__iexact=name).exists():
            msg = f"A group called “{name}” already exists."
            raise ToolError(msg)
        grants = parse_grants(arguments, "arguments")
        if arguments.get("admin_access", True):
            grants.add(("model", ADMIN_ACCESS))
        check_can_grant(context.user, grants, "create groups")
        return name, grants

    def prepare(self, context, **arguments):
        name, grants = self.check(context, arguments)
        rows = [{"label": _("Name"), "value": name, "assumed": False}, *diff_rows(grants, set())]
        return Prepared(title=_("Create group “%(name)s”") % {"name": name}, rows=rows)

    def apply(self, context, arguments, state):
        name, grants = self.check(context, arguments)
        group = Group.objects.create(name=name)
        apply_grants(group, grants, set())
        log(instance=group, action="wagtail.create", user=context.user)
        return {
            "summary": _("Created group “%(name)s” (id %(id)s).") % {"name": group.name, "id": group.pk},
            "object_id": group.pk,
        }


class EditGroup(WriteTool):
    name = "edit_group"
    label = gettext_lazy("Edit group")
    description = (
        "Prepare changes to a group: rename it, and add or remove permissions. Only what you list changes; "
        "nothing is replaced wholesale."
    )
    input_schema = {
        "type": "object",
        "properties": {
            "group_id": {"type": "integer"},
            "name": {"type": "string", "maxLength": 150},
            "admin_access": {"type": "boolean"},
            "add": {"type": "object", "properties": GRANT_PROPERTIES, "additionalProperties": False},
            "remove": {"type": "object", "properties": GRANT_PROPERTIES, "additionalProperties": False},
        },
        "required": ["group_id"],
        "additionalProperties": False,
    }

    def is_available(self, context):
        return group_policy().user_has_permission(context.user, "change")

    def check(self, context, arguments):
        group = Group.objects.filter(pk=arguments["group_id"]).first()
        if group is None:
            msg = f"No group with id {arguments['group_id']}."
            raise ToolError(msg)
        current = group_grants(group)
        add = parse_grants(arguments.get("add") or {}, "add") - current
        remove = parse_grants(arguments.get("remove") or {}, "remove") & current
        if arguments.get("admin_access") is True and ("model", ADMIN_ACCESS) not in current:
            add.add(("model", ADMIN_ACCESS))
        if arguments.get("admin_access") is False and ("model", ADMIN_ACCESS) in current:
            remove.add(("model", ADMIN_ACCESS))
        if not context.user.is_superuser and remove and context.user.groups.filter(pk=group.pk).exists():
            msg = "You can't remove permissions from a group you belong to; ask another administrator."
            raise ToolError(msg)
        check_can_grant(context.user, add, "give a group permissions")
        name = _name(arguments["name"]) if "name" in arguments else None
        if name and Group.objects.filter(name__iexact=name).exclude(pk=group.pk).exists():
            msg = f"A group called “{name}” already exists."
            raise ToolError(msg)
        if not add and not remove and not name:
            msg = "Nothing to change (the group already has these permissions)."
            raise ToolError(msg)
        return group, add, remove, name

    def prepare(self, context, **arguments):
        group, add, remove, name = self.check(context, arguments)
        rows = []
        if name:
            rows.append({"label": _("Name"), "value": f"{group.name} → {name}", "assumed": False})
        rows += diff_rows(add, remove)
        members = group.user_set.count()
        return Prepared(
            title=_("Change group “%(name)s”") % {"name": group.name},
            rows=rows,
            warnings=[
                ngettext(
                    "This changes what its %(count)s member can do.",
                    "This changes what its %(count)s members can do.",
                    members,
                )
                % {"count": members}
            ]
            if members
            else [],
        )

    def apply(self, context, arguments, state):
        group, add, remove, name = self.check(context, arguments)
        if name:
            group.name = name
            group.save()
        apply_grants(group, add, remove)
        log(instance=group, action="wagtail.edit", user=context.user)
        return {"summary": _("Changed group “%(name)s”.") % {"name": group.name}, "object_id": group.pk}


GROUP_TOOLS = [ListPermissions, CreateGroup, EditGroup]
