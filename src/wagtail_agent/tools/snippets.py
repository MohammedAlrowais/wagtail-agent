"""Tools that change snippets, following the snippet admin's create, edit and publish views."""

import hashlib
import json

from django.utils.translation import gettext as _
from django.utils.translation import gettext_lazy
from wagtail.admin.admin_url_finder import AdminURLFinder
from wagtail.log_actions import log
from wagtail.models import DraftStateMixin
from wagtail.models import Locale
from wagtail.models import LockableMixin
from wagtail.models import PreviewableMixin
from wagtail.models import RevisionMixin
from wagtail.models import TranslatableMixin
from wagtail.models import WorkflowMixin
from wagtail.permission_policies import ModelPermissionPolicy

from . import content
from . import schema
from .base import Prepared
from .base import ToolError
from .base import WriteTool
from .pages import CONTENT_HELP
from .pages import CONTENT_PROPERTIES
from .pages import _check_same_mode
from .read import _snippet_model
from .read import _snippet_models


def _policy(model):
    return ModelPermissionPolicy(model)


def _can(context, model, action):
    return _policy(model).user_has_permission(context.user, action)


def _edit_url(context, obj):
    return AdminURLFinder(context.user).get_edit_url(obj)


def _drafts(model):
    return issubclass(model, DraftStateMixin)


def _lock_check(context, obj):
    if isinstance(obj, LockableMixin):
        lock = obj.get_lock()
        if lock and lock.for_user(context.user):
            msg = f"“{obj}” is locked: {lock.get_message(context.user)}"
            raise ToolError(msg)


def _mode(context, model, obj, publishing):
    """ "draft", "publish", "submit" or "save" (snippets without drafts are live when saved)."""
    if not _drafts(model):
        return "save"
    if not publishing:
        return "draft"
    if _can(context, model, "publish"):
        return "publish"
    if issubclass(model, WorkflowMixin) and obj.get_workflow() is not None:
        return "submit"
    msg = "You may not publish this snippet and it has no moderation workflow; save it as a draft instead."
    raise ToolError(msg)


def _fingerprint(obj, model):
    return hashlib.sha256(json.dumps(schema.serialize(obj, model), sort_keys=True, default=str).encode()).hexdigest()


def _finish(context, model, obj, mode, created):
    """Save as the snippet admin does, then publish or start the workflow."""
    revision = None
    if _drafts(model) and created:
        obj.live = False
    if not _drafts(model) or created:
        obj.save()
    if issubclass(model, RevisionMixin):
        revision = obj.save_revision(user=context.user, log_action=not created)
    if created:
        log(instance=obj, action="wagtail.create", user=context.user, revision=revision, content_changed=True)
    elif not issubclass(model, RevisionMixin):
        log(instance=obj, action="wagtail.edit", user=context.user, content_changed=True)
    if mode == "publish":
        revision.publish(user=context.user, log_action=True)
        return _("published")
    if mode == "submit":
        obj.get_workflow().start(obj, context.user)
        return _("submitted for moderation")
    if mode == "draft":
        return _("saved as a draft")
    return _("saved")


def _mode_row(mode):
    values = {
        "save": _("Saved live as soon as you confirm (this snippet type has no drafts)"),
        "draft": _("Saved as a draft"),
        "publish": _("Publish"),
        "submit": _("Submit for moderation"),
    }
    return {"label": _("Then"), "value": values[mode], "assumed": False}


class _SnippetTool(WriteTool):
    action = "add"

    def is_available(self, context):
        return any(_can(context, m, self.action) for m in _snippet_models(context.user))


class CreateSnippet(_SnippetTool):
    name = "create_snippet"
    label = gettext_lazy("Create snippet")
    description = (
        "Prepare a new snippet (reusable content such as a category or a person) for the user to confirm. "
        "Call describe_model for the snippet type first. Snippet types with drafts are saved as a draft "
        "unless publish=true; others are live as soon as they are saved." + CONTENT_HELP
    )
    input_schema = {
        "type": "object",
        "properties": {
            "model": {"type": "string", "description": 'Snippet model label, e.g. "base.Person".'},
            "locale": {"type": "string", "description": "Language code, for translatable snippets."},
            **CONTENT_PROPERTIES,
        },
        "required": ["model", "fields"],
        "additionalProperties": False,
    }

    def build(self, context, arguments):
        model = _snippet_model(context.user, arguments["model"])
        if not _can(context, model, "add"):
            msg = f"You may not add {model._meta.verbose_name_plural}."  # noqa: SLF001
            raise ToolError(msg)
        obj = model()
        if issubclass(model, TranslatableMixin):
            code = arguments.get("locale")
            locale = Locale.objects.filter(language_code=code).first() if code else Locale.get_default()
            if locale is None:
                msg = f"No locale {code!r}."
                raise ToolError(msg)
            obj.locale = locale
        errors = []
        names = content.set_fields(obj, arguments.get("fields") or {}, context, errors)
        relations = content.set_child_items(obj, arguments.get("child_items") or {}, context, errors)
        content.validate_instance(obj, errors, exclude=["latest_revision", "live_revision"])
        content.validate_children(obj, relations, errors)
        if errors:
            raise content.ContentErrors(errors)
        return model, obj, names, relations

    def prepare(self, context, **arguments):
        model, obj, names, relations = self.build(context, arguments)
        publishing = bool(arguments.get("publish"))
        warnings = []
        if content.has_confirm_marker(arguments):
            if publishing or not _drafts(model):
                msg = "The content still has [confirm: …] markers; ask the user for the missing facts first."
                raise ToolError(msg)
            warnings.append(_("The content has points marked [confirm: …] for you to check before publishing."))
        mode = _mode(context, model, obj, publishing)
        rows = content.rows_for(obj, names, relations, set(arguments.get("assumed_fields") or []))
        rows.append(_mode_row(mode))
        return Prepared(
            title=_("Create %(type)s “%(title)s”") % {"type": model._meta.verbose_name, "title": obj},  # noqa: SLF001
            rows=rows,
            warnings=warnings,
            state={"mode": mode},
            preview=isinstance(obj, PreviewableMixin) and obj.is_previewable(),
        )

    def apply(self, context, arguments, state):
        model, obj, *_rest = self.build(context, arguments)
        mode = _mode(context, model, obj, state.get("mode") in ("publish", "submit"))
        _check_same_mode(mode, state)
        outcome = _finish(context, model, obj, mode, created=True)
        return {
            "summary": _("Created “%(title)s”, %(outcome)s.") % {"title": obj, "outcome": outcome},
            "object_id": obj.pk,
            "edit_url": _edit_url(context, obj),
        }

    def preview_object(self, context, arguments):
        return self.build(context, arguments)[1]


class EditSnippet(_SnippetTool):
    name = "edit_snippet"
    label = gettext_lazy("Edit snippet")
    action = "change"
    description = (
        "Prepare changes to a snippet for the user to confirm. Only the fields you give change. Snippet "
        "types with drafts get a new draft (published only if publish=true); others change live." + CONTENT_HELP
    )
    input_schema = {
        "type": "object",
        "properties": {"model": {"type": "string"}, "id": {"type": "integer"}, **CONTENT_PROPERTIES},
        "required": ["model", "id"],
        "additionalProperties": False,
    }

    def build(self, context, arguments):
        model = _snippet_model(context.user, arguments["model"])
        current = model._default_manager.filter(pk=arguments["id"]).first()  # noqa: SLF001
        if current is None:
            msg = f"No {arguments['model']} with id {arguments['id']}."
            raise ToolError(msg)
        if not _policy(model).user_has_permission_for_instance(context.user, "change", current):
            msg = f"You may not change “{current}”."
            raise ToolError(msg)
        _lock_check(context, current)
        obj = current.get_latest_revision_as_object() if _drafts(model) else current
        errors = []
        names = content.set_fields(obj, arguments.get("fields") or {}, context, errors)
        relations = content.set_child_items(obj, arguments.get("child_items") or {}, context, errors)
        if not names and not relations:
            errors.append("nothing to change: give `fields` or `child_items`")
        content.validate_instance(obj, errors, exclude=["latest_revision", "live_revision"])
        content.validate_children(obj, relations, errors)
        if errors:
            raise content.ContentErrors(errors)
        return model, current, obj, names, relations

    def prepare(self, context, **arguments):
        model, current, obj, names, relations = self.build(context, arguments)
        publishing = bool(arguments.get("publish"))
        if content.has_confirm_marker(arguments) and (publishing or not _drafts(model)):
            msg = "The content still has [confirm: …] markers; ask the user for the missing facts first."
            raise ToolError(msg)
        mode = _mode(context, model, current, publishing)
        rows = [{"label": _("Snippet"), "value": str(current), "assumed": False}]
        rows += content.rows_for(obj, names, relations, set(arguments.get("assumed_fields") or []))
        rows.append(_mode_row(mode))
        fresh = model._default_manager.get(pk=current.pk)  # noqa: SLF001 - before this card's changes
        state = {"mode": mode, "fingerprint": _fingerprint(fresh, model)}
        if issubclass(model, RevisionMixin):
            state["base_revision_id"] = current.latest_revision_id
        return Prepared(
            title=_("Edit “%(title)s”") % {"title": current},
            rows=rows,
            state=state,
            preview=isinstance(obj, PreviewableMixin) and obj.is_previewable(),
        )

    def apply(self, context, arguments, state):
        model = _snippet_model(context.user, arguments["model"])
        current = model._default_manager.filter(pk=arguments["id"]).first()  # noqa: SLF001
        if current is None:
            raise ToolError(_("The snippet no longer exists."))
        stale = not context.changed_by_card(current) and (
            current.latest_revision_id != state.get("base_revision_id")
            if "base_revision_id" in state
            else _fingerprint(current, model) != state.get("fingerprint")
        )
        if stale:
            raise ToolError(_("The snippet was changed by someone else since this card was made. Ask again."))
        model, current, obj, *_rest = self.build(context, arguments)
        mode = _mode(context, model, current, state.get("mode") in ("publish", "submit"))
        _check_same_mode(mode, state)
        outcome = _finish(context, model, obj, mode, created=False)
        context.mark_changed(current)
        return {
            "summary": _("Changed “%(title)s”, %(outcome)s.") % {"title": obj, "outcome": outcome},
            "object_id": obj.pk,
            "edit_url": _edit_url(context, obj),
        }

    def preview_object(self, context, arguments):
        return self.build(context, arguments)[2]


class PublishSnippet(_SnippetTool):
    name = "publish_snippet"
    label = gettext_lazy("Publish snippet")
    action = "publish"
    description = "Prepare publishing a snippet's latest draft (snippet types with drafts only)."
    input_schema = {
        "type": "object",
        "properties": {"model": {"type": "string"}, "id": {"type": "integer"}},
        "required": ["model", "id"],
        "additionalProperties": False,
    }

    def is_available(self, context):
        return any(
            _drafts(m)
            and (_can(context, m, "publish") or (issubclass(m, WorkflowMixin) and _can(context, m, "change")))
            for m in _snippet_models(context.user)
        )

    def check(self, context, arguments):
        model = _snippet_model(context.user, arguments["model"])
        if not _drafts(model):
            msg = f"{arguments['model']} snippets have no drafts: they are live once saved."
            raise ToolError(msg)
        obj = model._default_manager.filter(pk=arguments["id"]).first()  # noqa: SLF001
        if obj is None:
            msg = f"No {arguments['model']} with id {arguments['id']}."
            raise ToolError(msg)
        _lock_check(context, obj)
        if obj.live and not obj.has_unpublished_changes:
            msg = f"“{obj}” is already live with no unpublished changes."
            raise ToolError(msg)
        if content.has_confirm_marker(schema.serialize(obj.get_latest_revision_as_object(), model)):
            msg = "The latest draft still has [confirm: …] markers; resolve them before publishing."
            raise ToolError(msg)
        mode = _mode(context, model, obj, True)
        if mode == "submit" and not _policy(model).user_has_permission_for_instance(context.user, "change", obj):
            msg = f"You may not change “{obj}”, so you can't submit it for moderation."
            raise ToolError(msg)
        return model, obj, mode

    def prepare(self, context, **arguments):
        model, obj, mode = self.check(context, arguments)
        rows = [{"label": _("Snippet"), "value": str(obj), "assumed": False}, _mode_row(mode)]
        return Prepared(
            title=_("Publish “%(title)s”") % {"title": obj},
            rows=rows,
            state={"mode": mode, "base_revision_id": obj.latest_revision_id},
        )

    def apply(self, context, arguments, state):
        model, obj, mode = self.check(context, arguments)
        if obj.latest_revision_id != state.get("base_revision_id") and not context.changed_by_card(obj):
            raise ToolError(_("The snippet was changed by someone else since this card was made. Ask again."))
        _check_same_mode(mode, state)
        if mode == "publish":
            obj.latest_revision.publish(user=context.user, log_action=True)
            outcome = _("published")
        else:
            obj.get_workflow().start(obj, context.user)
            outcome = _("submitted for moderation")
        context.mark_changed(obj)
        return {
            "summary": _("“%(title)s” %(outcome)s.") % {"title": obj, "outcome": outcome},
            "object_id": obj.pk,
            "edit_url": _edit_url(context, obj),
        }


SNIPPET_TOOLS = [CreateSnippet, EditSnippet, PublishSnippet]
