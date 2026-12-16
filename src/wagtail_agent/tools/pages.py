"""Tools that change pages. Each one prepares a card; nothing is written until the user confirms.

Every permission is checked twice: when the card is prepared and again when it
is applied, with the same rules the admin uses for this user.
"""

from django import forms
from django.conf import settings
from django.core.exceptions import ValidationError
from django.urls import reverse
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from django.utils.translation import gettext as _
from django.utils.translation import gettext_lazy
from django.utils.translation import ngettext
from wagtail.actions.copy_page import CopyPageAction
from wagtail.actions.move_page import MovePageAction
from wagtail.actions.revert_to_page_revision import RevertToPageRevisionAction
from wagtail.actions.unpublish_page import UnpublishPageAction
from wagtail.admin.admin_url_finder import AdminURLFinder
from wagtail.models import Page
from wagtail.permission_policies.pages import PagePermissionPolicy

from . import content
from . import schema
from .base import Prepared
from .base import Tool
from .base import ToolError
from .base import WriteTool

MAX_PARENT_CHOICES = 12

CONTENT_HELP = (
    " `fields` maps field names to values exactly as describe_model lists them. Rich text is simple HTML "
    '(only the features the field allows); link pages with href="page:ID" and documents with '
    'href="document:ID". StreamField values are lists of {"type", "value"}. References (images, '
    'snippets, pages) are ids; a file the user dropped in the chat is "upload:N" (create it with '
    "create_image or create_document in the same answer too). `child_items` replaces inline lists "
    "such as FAQs. List every field you filled in without the user saying so in `assumed_fields`. "
    "Never invent facts: write [confirm: short question] where a fact is unknown; the user answers it on the card."
)

CONTENT_PROPERTIES = {
    "fields": {"type": "object", "description": "Field name -> value."},
    "child_items": {"type": "object", "description": "Inline list name -> list of items (replaces the list)."},
    "assumed_fields": {
        "type": "array",
        "items": {"type": "string"},
        "description": "Fields you filled without being told (shown to the user as assumptions).",
    },
    "publish": {
        "type": "boolean",
        "description": "Also publish (or submit for moderation) once saved. Only when the user asked to publish.",
    },
}


def _explorable(user):
    """The pages the user could see in the admin, but none of a type the project keeps from the agent."""
    return schema.allowed_pages(PagePermissionPolicy().explorable_instances(user))


def refuse_hidden_below(page, doing):
    """Refuse ``doing`` (e.g. "deleted") to ``page`` when it would reach child pages the agent may not use."""
    if schema.hidden_pages(page.get_descendants()).exists():
        msg = f"“{page.title}” has child pages of a type the assistant may not use, so it can't be {doing} here."
        raise ToolError(msg)


def _page(context, page_id):
    page = _explorable(context.user).filter(pk=page_id).first()
    if page is None:
        msg = f"No page with id {page_id} that you can see."
        raise ToolError(msg)
    return page.specific


def _edit_url(context, page):
    return AdminURLFinder(context.user).get_edit_url(page)


def _preview_url(page):
    """The page's latest draft, rendered by the site (Wagtail's "View draft")."""
    return reverse("wagtailadmin_pages:view_draft", args=[page.pk])


def _embed_url(page):
    """The same, from the agent's own view that may be shown in a frame on the chat page.

    Sites often send ``X-Frame-Options: DENY``; like Wagtail's own preview, this view
    allows framing by the same site.
    """
    return reverse("wagtail_agent_page_preview", args=[page.pk])


def _check_lock(context, page):
    lock = page.get_lock()
    if lock and lock.for_user(context.user):
        msg = f"The page is locked: {lock.get_message(context.user)}"
        raise ToolError(msg)


def _publish_mode(context, perms, page_for_workflow):
    """ "publish" when the user may publish, "submit" when a workflow takes over, else ToolError."""
    if perms.can_publish():
        return "publish"
    workflow = page_for_workflow.get_workflow()
    if workflow is not None:
        return "submit"
    msg = "You may not publish this page, and it has no moderation workflow. It can only be saved as a draft."
    raise ToolError(msg)


def _check_same_mode(mode, state):
    """The card said publish or submit; refuse to silently do the other."""
    if state.get("mode", mode) != mode:
        msg = (
            f"Your permissions changed since this card was made: it said {state['mode']}, but it would now "
            f"{mode}. Nothing was changed; ask again."
        )
        raise ToolError(msg)


def _publish_row(mode, workflow_name=""):
    if mode == "publish":
        return {"label": _("Then"), "value": _("Publish"), "assumed": False}
    return {
        "label": _("Then"),
        "value": _("Submit to “%(workflow)s” for moderation") % {"workflow": workflow_name},
        "assumed": False,
    }


def _check_markers(arguments, publishing, page):
    """``page`` is the page as it will be saved: markers kept from an earlier draft count too."""
    marked = content.has_confirm_marker(arguments) or content.has_confirm_marker(schema.serialize(page))
    if marked and publishing:
        msg = (
            "The content still has [confirm: …] markers, so it can't be published. Save it as a draft "
            "(publish=false) and ask the user for the missing facts."
        )
        raise ToolError(msg)
    if marked:
        return [_("The content has points marked [confirm: …] for you to check before publishing.")]
    return []


def _after_save(context, page, revision, mode):
    """Publish, or start the workflow, as the admin's buttons would."""
    if mode == "publish":
        revision.publish(user=context.user, log_action=True)
        if revision.approved_go_live_at:
            return _("scheduled to go live on %(date)s") % {"date": _when(revision.approved_go_live_at)}
        return _("published")
    if mode == "submit":
        page.get_workflow().start(page, context.user)
        return _("submitted for moderation")
    return _("saved as a draft")


def _when(moment):
    return timezone.localtime(moment).strftime("%Y-%m-%d %H:%M")


# --- finding where a page goes ---------------------------------------------------------


def valid_parents(model, user):
    """Pages under which ``user`` may add a ``model`` page."""
    types = [m for m in model.allowed_parent_page_models() if m is not Page]
    candidates = _explorable(user).type(*types) if types else _explorable(user).none()
    out = []
    for parent in candidates.specific()[:200]:
        if model.can_create_at(parent) and parent.permissions_for_user(user).can_add_subpage():
            out.append(parent)
    return out


def _parent_for(context, model, parent_id):
    if parent_id:
        parent = _page(context, parent_id)
        if not parent.permissions_for_user(context.user).can_add_subpage():
            msg = f"You may not add pages under “{parent.title}” (id {parent.pk})."
            raise ToolError(msg)
        if not model.can_create_at(parent):
            allowed = [schema.label(m) for m in model.allowed_parent_page_models()]
            msg = (
                f"A {schema.label(model)} can't be created under “{parent.title}” "
                f"({schema.label(parent.specific_class)}). Allowed parent types: {allowed}; "
                "or the type's maximum number of pages is reached."
            )
            raise ToolError(msg)
        return parent
    parents = valid_parents(model, context.user)
    if not parents:
        msg = f"There is nowhere you may add a {schema.label(model)} page."
        raise ToolError(msg)
    if len(parents) > 1:
        listed = "; ".join(f"“{p.title}” (id {p.pk}, {p.url_path})" for p in parents[:MAX_PARENT_CHOICES])
        msg = (
            f"Several places can hold this page: {listed}. Ask the user which one with ask_user, "
            "then call again with parent_id."
        )
        raise ToolError(msg)
    return parents[0]


# --- create ------------------------------------------------------------------------------


class CreatePage(WriteTool):
    name = "create_page"
    label = gettext_lazy("Create page")
    description = (
        "Prepare a new page for the user to confirm. It is saved as a draft (and published only if "
        "publish=true). Call describe_model for the page type first. Without parent_id the page goes "
        "under the only place it can; if there are several you are told to ask." + CONTENT_HELP
    )
    input_schema = {
        "type": "object",
        "properties": {
            "page_type": {"type": "string", "description": 'Model label, e.g. "news.NewsPage".'},
            "parent_id": {"type": "integer"},
            **CONTENT_PROPERTIES,
        },
        "required": ["page_type", "fields"],
        "additionalProperties": False,
    }

    def is_available(self, context):
        return PagePermissionPolicy().user_has_any_permission(context.user, ["add"])

    def build(self, context, arguments):
        model = schema.find_model(arguments["page_type"])
        if model is None or not schema.is_page_model(model) or model not in schema.page_models():
            msg = f"No page type called {arguments['page_type']!r}."
            raise ToolError(msg)
        if not model.is_creatable:
            msg = f"{schema.label(model)} pages can't be created."
            raise ToolError(msg)
        parent = _parent_for(context, model, arguments.get("parent_id"))
        page = model(owner=context.user, live=False)
        errors = []
        names = content.set_fields(page, arguments.get("fields") or {}, context, errors)
        relations = content.set_child_items(page, arguments.get("child_items") or {}, context, errors)
        assumed = set(arguments.get("assumed_fields") or [])
        if not page.slug and page.title:
            page.slug = content.unique_slug(page.title, parent)
            names.append("slug")
            assumed.add("slug")
        content.position_under(page, parent)
        content.validate_instance(page, errors, exclude=["live_revision", "latest_revision"])
        content.validate_schedule(page, errors)
        content.validate_children(page, relations, errors)
        if errors:
            raise content.ContentErrors(errors)
        return page, parent, names, relations, assumed

    def prepare(self, context, **arguments):
        page, parent, names, relations, assumed = self.build(context, arguments)
        publishing = bool(arguments.get("publish"))
        warnings = _check_markers(arguments, publishing, page)
        rows = [{"label": _("Under"), "value": f"{parent.title} ({parent.url_path})", "assumed": False}]
        rows += content.rows_for(page, names, relations, assumed)
        mode = "draft"
        if publishing:
            perms = parent.permissions_for_user(context.user)
            mode = "publish" if perms.can_publish_subpage() else _publish_mode(context, perms, parent)
            rows.append(_publish_row(mode, getattr(parent.get_workflow(), "name", "")))
            warnings += _schedule_warning(page)
        title = _("Create %(type)s “%(title)s”") % {"type": page._meta.verbose_name, "title": page.title}  # noqa: SLF001
        return Prepared(title=title, rows=rows, warnings=warnings, state={"mode": mode}, preview=page.is_previewable())

    def apply(self, context, arguments, state):
        page, parent, *_rest = self.build(context, arguments)
        mode = state.get("mode", "draft")
        if mode == "publish" and not parent.permissions_for_user(context.user).can_publish_subpage():
            msg = "You may no longer publish here."
            raise ToolError(msg)
        page.path = page.depth = None
        parent.add_child(instance=page)
        revision = page.save_revision(user=context.user, log_action=True)
        outcome = _after_save(context, page, revision, mode)
        return {
            "summary": _("Created “%(title)s”, %(outcome)s.") % {"title": page.title, "outcome": outcome},
            "object_id": page.pk,
            "edit_url": _edit_url(context, page),
            "preview_url": _preview_url(page),
        }

    def preview_object(self, context, arguments):
        return self.build(context, arguments)[0]


def _schedule_warning(page):
    if page.go_live_at and page.go_live_at > timezone.now():
        return [_("Publishing at a future time needs the publish_scheduled command to run regularly (cron).")]
    return []


# --- edit --------------------------------------------------------------------------------


class EditPage(WriteTool):
    name = "edit_page"
    label = gettext_lazy("Edit page")
    description = (
        "Prepare changes to an existing page for the user to confirm. Only the fields you give change; "
        "the rest stays as in the latest draft. Saves a new draft revision (and publishes only if "
        "publish=true)." + CONTENT_HELP
    )
    input_schema = {
        "type": "object",
        "properties": {"page_id": {"type": "integer"}, **CONTENT_PROPERTIES},
        "required": ["page_id"],
        "additionalProperties": False,
    }

    def is_available(self, context):
        return PagePermissionPolicy().user_has_any_permission(context.user, ["change"])

    def build(self, context, arguments):
        page = _page(context, arguments["page_id"])
        if not page.permissions_for_user(context.user).can_edit():
            msg = f"You may not edit “{page.title}”."
            raise ToolError(msg)
        _check_lock(context, page)
        draft = page.get_latest_revision_as_object()
        errors = []
        names = content.set_fields(draft, arguments.get("fields") or {}, context, errors)
        relations = content.set_child_items(draft, arguments.get("child_items") or {}, context, errors)
        if not names and not relations:
            errors.append("nothing to change: give `fields` or `child_items`")
        content.validate_instance(draft, errors, exclude=["live_revision", "latest_revision"])
        content.validate_schedule(draft, errors)
        content.validate_children(draft, relations, errors)
        if errors:
            raise content.ContentErrors(errors)
        return page, draft, names, relations

    def prepare(self, context, **arguments):
        page, draft, names, relations = self.build(context, arguments)
        assumed = set(arguments.get("assumed_fields") or [])
        publishing = bool(arguments.get("publish"))
        warnings = _check_markers(arguments, publishing, draft)
        latest = page.latest_revision
        if page.has_unpublished_changes and latest and latest.user_id and latest.user_id != context.user.pk:
            warnings.append(
                _("%(user)s has unpublished changes on this page; they are kept in the new draft.")
                % {"user": latest.user.get_username()}
            )
        if page.workflow_in_progress:
            warnings.append(_("The page is in moderation; saving changes may restart its workflow."))
        rows = [{"label": _("Page"), "value": f"{page.title} ({page.url_path})", "assumed": False}]
        rows += content.rows_for(draft, names, relations, assumed)
        mode = "draft"
        if publishing:
            mode = _publish_mode(context, page.permissions_for_user(context.user), page)
            rows.append(_publish_row(mode, getattr(page.get_workflow(), "name", "")))
            warnings += _schedule_warning(draft)
        return Prepared(
            title=_("Edit “%(title)s”") % {"title": page.title},
            rows=rows,
            warnings=warnings,
            state={"mode": mode, "base_revision_id": page.latest_revision_id},
            preview=draft.is_previewable(),
        )

    def apply(self, context, arguments, state):
        page, draft, *_rest = self.build(context, arguments)
        _check_stale(context, page, state)
        mode = state.get("mode", "draft")
        if mode != "draft":
            _check_markers(arguments, True, draft)
            mode = _publish_mode(context, page.permissions_for_user(context.user), page)
            _check_same_mode(mode, state)
        revision = draft.save_revision(user=context.user, log_action=True)
        outcome = _after_save(context, page, revision, mode)
        context.mark_changed(page)
        return {
            "summary": _("Changed “%(title)s”, %(outcome)s.") % {"title": draft.title, "outcome": outcome},
            "object_id": page.pk,
            "edit_url": _edit_url(context, page),
            "preview_url": _preview_url(page),
        }

    def preview_object(self, context, arguments):
        return self.build(context, arguments)[1]


def _check_stale(context, page, state):
    base = state.get("base_revision_id")
    if base is not None and page.latest_revision_id != base and not context.changed_by_card(page):
        msg = _("The page was changed by someone else since this card was made. Ask the assistant again.")
        raise ToolError(msg)


# --- publish / unpublish ----------------------------------------------------------------------


class PublishPage(WriteTool):
    name = "publish_page"
    label = gettext_lazy("Publish page")
    description = (
        "Prepare publishing a page's latest draft, now or at go_live_at (ISO date-time). If the user may "
        "not publish but the page has a moderation workflow, it is submitted to the workflow instead."
    )
    input_schema = {
        "type": "object",
        "properties": {"page_id": {"type": "integer"}, "go_live_at": {"type": "string"}},
        "required": ["page_id"],
        "additionalProperties": False,
    }

    def is_available(self, context):
        return PagePermissionPolicy().user_has_any_permission(context.user, ["publish", "change"])

    def check(self, context, arguments):
        page = _page(context, arguments["page_id"])
        _check_lock(context, page)
        if page.live and not page.has_unpublished_changes and not arguments.get("go_live_at"):
            msg = f"“{page.title}” is already live with no unpublished changes."
            raise ToolError(msg)
        perms = page.permissions_for_user(context.user)
        mode = _publish_mode(context, perms, page)
        if mode == "submit" and not perms.can_edit():
            msg = f"You may not edit or publish “{page.title}”, so you can't submit it for moderation."
            raise ToolError(msg)
        if mode == "submit" and page.workflow_in_progress:
            msg = f"“{page.title}” is already in moderation."
            raise ToolError(msg)
        draft = page.get_latest_revision_as_object()
        if content.has_confirm_marker(schema.serialize(draft)):
            msg = "The latest draft still has [confirm: …] markers; resolve them before publishing."
            raise ToolError(msg)
        go_live = None
        if arguments.get("go_live_at"):
            go_live = parse_datetime(arguments["go_live_at"])
            if go_live is None:
                msg = "go_live_at must be an ISO date-time, e.g. 2026-12-18T09:00."
                raise ToolError(msg)
            if timezone.is_naive(go_live):
                go_live = timezone.make_aware(go_live)
            if go_live <= timezone.now():
                msg = "go_live_at must be in the future."
                raise ToolError(msg)
        return page, draft, mode, go_live

    def prepare(self, context, **arguments):
        page, draft, mode, go_live = self.check(context, arguments)
        # Without go_live_at, the draft's own go-live date still schedules it.
        scheduled = go_live or (draft.go_live_at if draft.go_live_at and draft.go_live_at > timezone.now() else None)
        rows = [{"label": _("Page"), "value": f"{page.title} ({page.url_path})", "assumed": False}]
        warnings = []
        if mode == "publish":
            value = _("Publish on %(date)s") % {"date": _when(scheduled)} if scheduled else _("Publish now")
            rows.append({"label": _("Action"), "value": value, "assumed": False})
        else:
            rows.append(_publish_row(mode, page.get_workflow().name))
        if scheduled:
            warnings.append(
                _("Publishing at a future time needs the publish_scheduled command to run regularly (cron).")
            )
        title = _("Publish “%(title)s”") % {"title": page.title}
        if mode == "submit":
            title = _("Submit “%(title)s” for moderation") % {"title": page.title}
        return Prepared(
            title=title, rows=rows, warnings=warnings, state={"mode": mode, "base_revision_id": page.latest_revision_id}
        )

    def apply(self, context, arguments, state):
        page, draft, mode, go_live = self.check(context, arguments)
        _check_stale(context, page, state)
        _check_same_mode(mode, state)
        revision = page.latest_revision
        if go_live:
            draft.go_live_at = go_live
            revision = draft.save_revision(user=context.user, log_action=True)
        outcome = _after_save(context, page, revision, mode)
        context.mark_changed(page)
        return {
            "summary": _("“%(title)s” %(outcome)s.") % {"title": page.title, "outcome": outcome},
            "object_id": page.pk,
            "edit_url": _edit_url(context, page),
        }


class UnpublishPage(WriteTool):
    name = "unpublish_page"
    label = gettext_lazy("Unpublish page")
    description = "Prepare taking a live page offline (it stays as a draft), optionally with its child pages."
    input_schema = {
        "type": "object",
        "properties": {"page_id": {"type": "integer"}, "include_descendants": {"type": "boolean"}},
        "required": ["page_id"],
        "additionalProperties": False,
    }

    def is_available(self, context):
        return PagePermissionPolicy().user_has_any_permission(context.user, ["publish"])

    def check(self, context, arguments):
        page = _page(context, arguments["page_id"])
        if not page.live:
            msg = f"“{page.title}” is not live."
            raise ToolError(msg)
        if not page.permissions_for_user(context.user).can_unpublish():
            msg = f"You may not unpublish “{page.title}”."
            raise ToolError(msg)
        _check_lock(context, page)
        if arguments.get("include_descendants"):
            refuse_hidden_below(page, "unpublished with its child pages")
        return page

    def prepare(self, context, **arguments):
        page = self.check(context, arguments)
        rows = [{"label": _("Page"), "value": f"{page.title} ({page.url_path})", "assumed": False}]
        if arguments.get("include_descendants"):
            count = page.get_descendants().live().count()
            rows.append(
                {
                    "label": _("Also"),
                    "value": ngettext("%(count)s live child page", "%(count)s live child pages", count)
                    % {"count": count},
                    "assumed": False,
                }
            )
        return Prepared(title=_("Unpublish “%(title)s”") % {"title": page.title}, rows=rows)

    def apply(self, context, arguments, state):
        page = self.check(context, arguments)
        UnpublishPageAction(
            page, user=context.user, include_descendants=bool(arguments.get("include_descendants"))
        ).execute()
        return {
            "summary": _("“%(title)s” is no longer live.") % {"title": page.title},
            "object_id": page.pk,
            "edit_url": _edit_url(context, page),
        }


# --- move / copy / revert ----------------------------------------------------------------------


class MovePage(WriteTool):
    name = "move_page"
    label = gettext_lazy("Move page")
    description = "Prepare moving a page (with its child pages) under another parent page."
    input_schema = {
        "type": "object",
        "properties": {"page_id": {"type": "integer"}, "new_parent_id": {"type": "integer"}},
        "required": ["page_id", "new_parent_id"],
        "additionalProperties": False,
    }

    def is_available(self, context):
        return PagePermissionPolicy().user_has_any_permission(context.user, ["change"])

    def check(self, context, arguments):
        page = _page(context, arguments["page_id"])
        target = _page(context, arguments["new_parent_id"])
        if not page.permissions_for_user(context.user).can_move_to(target):
            msg = f"You may not move “{page.title}” under “{target.title}”."
            raise ToolError(msg)
        if not page.can_move_to(target):
            msg = f"A {schema.label(page.specific_class)} can't go under “{target.title}”."
            raise ToolError(msg)
        if not Page._slug_is_available(page.slug, target, page=page):  # noqa: SLF001 - as the admin's move view
            msg = (
                f"The slug {page.slug!r} is already in use under “{target.title}”. The page needs a unique "
                "slug there before it can be moved."
            )
            raise ToolError(msg)
        return page, target

    def prepare(self, context, **arguments):
        page, target = self.check(context, arguments)
        rows = [
            {"label": _("Page"), "value": f"{page.title} ({page.url_path})", "assumed": False},
            {"label": _("New parent"), "value": f"{target.title} ({target.url_path})", "assumed": False},
        ]
        warnings = []
        if page.numchild:
            count = page.get_descendants().count()
            warnings.append(
                ngettext("Its %(count)s child page moves with it.", "Its %(count)s child pages move with it.", count)
                % {"count": count}
            )
        if page.live:
            warnings.append(_("The page's address changes; links to the old address may break."))
        return Prepared(title=_("Move “%(title)s”") % {"title": page.title}, rows=rows, warnings=warnings)

    def apply(self, context, arguments, state):
        page, target = self.check(context, arguments)
        MovePageAction(page, target, pos="last-child", user=context.user).execute()
        return {
            "summary": _("Moved “%(title)s” under “%(parent)s”.") % {"title": page.title, "parent": target.title},
            "object_id": page.pk,
            "edit_url": _edit_url(context, page),
        }


class CopyPage(WriteTool):
    name = "copy_page"
    label = gettext_lazy("Copy page")
    description = (
        "Prepare a copy of a page under a parent (the same parent by default) with a new title. "
        "The copy is a draft unless publish_copies=true."
    )
    input_schema = {
        "type": "object",
        "properties": {
            "page_id": {"type": "integer"},
            "new_parent_id": {"type": "integer"},
            "new_title": {"type": "string"},
            "new_slug": {"type": "string"},
            "include_children": {"type": "boolean"},
            "publish_copies": {"type": "boolean"},
        },
        "required": ["page_id", "new_title"],
        "additionalProperties": False,
    }

    def is_available(self, context):
        return PagePermissionPolicy().user_has_any_permission(context.user, ["add"])

    def check(self, context, arguments):
        page = _page(context, arguments["page_id"])
        target = _page(context, arguments.get("new_parent_id") or page.get_parent().pk)
        recursive = bool(arguments.get("include_children"))
        if recursive:
            refuse_hidden_below(page, "copied with its child pages")
        perms = page.permissions_for_user(context.user)
        if not perms.can_copy_to(target, recursive):
            msg = f"You may not copy “{page.title}” under “{target.title}”."
            raise ToolError(msg)
        if arguments.get("publish_copies") and not target.permissions_for_user(context.user).can_publish_subpage():
            msg = "You may not publish pages there; copy without publish_copies."
            raise ToolError(msg)
        if arguments.get("publish_copies") and content.has_confirm_marker(arguments["new_title"]):
            msg = "The new title still has a [confirm: …] marker, so the copy can't be published."
            raise ToolError(msg)
        slug = arguments.get("new_slug") or content.unique_slug(arguments["new_title"], target)
        # As the admin's copy form.
        allow_unicode = getattr(settings, "WAGTAIL_ALLOW_UNICODE_SLUGS", True)
        try:
            slug = forms.SlugField(allow_unicode=allow_unicode, max_length=255).clean(slug)
        except ValidationError as exc:
            msg = f"new_slug {slug!r}: {' '.join(exc.messages)}"
            raise ToolError(msg) from exc
        if target.get_children().filter(slug=slug).exists():
            msg = f"The slug {slug!r} is already used under “{target.title}”."
            raise ToolError(msg)
        return page, target, slug, recursive

    def prepare(self, context, **arguments):
        page, target, slug, recursive = self.check(context, arguments)
        rows = [
            {"label": _("Copy of"), "value": f"{page.title} ({page.url_path})", "assumed": False},
            {"label": _("Under"), "value": f"{target.title} ({target.url_path})", "assumed": False},
            {"label": _("Title"), "value": arguments["new_title"], "assumed": False},
            {"label": _("Slug"), "value": slug, "assumed": not arguments.get("new_slug")},
        ]
        if recursive:
            descendants = page.get_descendants().count()
            rows.append(
                {
                    "label": _("With"),
                    "value": ngettext("%(count)s child page", "%(count)s child pages", descendants)
                    % {"count": descendants},
                    "assumed": False,
                }
            )
        return Prepared(title=_("Copy “%(title)s”") % {"title": page.title}, rows=rows)

    def apply(self, context, arguments, state):
        page, target, slug, recursive = self.check(context, arguments)
        copy = CopyPageAction(
            page,
            to=target,
            recursive=recursive,
            update_attrs={"title": arguments["new_title"], "slug": slug},
            keep_live=bool(arguments.get("publish_copies")),
            user=context.user,
        ).execute()
        return {
            "summary": _("Copied to “%(title)s”.") % {"title": copy.title},
            "object_id": copy.pk,
            "edit_url": _edit_url(context, copy),
        }


class RevertPage(WriteTool):
    name = "revert_page"
    label = gettext_lazy("Restore revision")
    description = "Prepare restoring an earlier revision of a page as its new draft (see get_page_history for ids)."
    input_schema = {
        "type": "object",
        "properties": {"page_id": {"type": "integer"}, "revision_id": {"type": "integer"}},
        "required": ["page_id", "revision_id"],
        "additionalProperties": False,
    }

    def is_available(self, context):
        return PagePermissionPolicy().user_has_any_permission(context.user, ["change"])

    def check(self, context, arguments):
        page = _page(context, arguments["page_id"])
        if not page.permissions_for_user(context.user).can_edit():
            msg = f"You may not edit “{page.title}”."
            raise ToolError(msg)
        _check_lock(context, page)
        revision = page.revisions.filter(pk=arguments["revision_id"]).first()
        if revision is None:
            msg = f"Page {page.pk} has no revision {arguments['revision_id']}."
            raise ToolError(msg)
        return page, revision

    def prepare(self, context, **arguments):
        page, revision = self.check(context, arguments)
        rows = [
            {"label": _("Page"), "value": f"{page.title} ({page.url_path})", "assumed": False},
            {
                "label": _("Restore"),
                "value": _("Revision of %(date)s by %(user)s")
                % {
                    "date": timezone.localtime(revision.created_at).strftime("%Y-%m-%d %H:%M"),
                    "user": revision.user.get_username() if revision.user else "—",
                },
                "assumed": False,
            },
        ]
        return Prepared(
            title=_("Restore an earlier version of “%(title)s”") % {"title": page.title},
            rows=rows,
            warnings=[_("It is saved as a new draft; publish it to make it live.")],
            state={"base_revision_id": page.latest_revision_id},
            preview=page.is_previewable(),
        )

    def apply(self, context, arguments, state):
        page, revision = self.check(context, arguments)
        _check_stale(context, page, state)
        RevertToPageRevisionAction(page, revision, user=context.user).execute()
        context.mark_changed(page)
        return {
            "summary": _("Restored an earlier version of “%(title)s” as a draft.") % {"title": page.title},
            "object_id": page.pk,
            "edit_url": _edit_url(context, page),
            "preview_url": _preview_url(page),
        }

    def preview_object(self, context, arguments):
        return self.check(context, arguments)[1].as_object()


# --- reading history, asking -------------------------------------------------------------------


class GetPageHistory(Tool):
    name = "get_page_history"
    label = gettext_lazy("Read page history")
    description = "The revisions of a page, newest first: ids, dates, authors, which one is live."
    input_schema = {
        "type": "object",
        "properties": {"page_id": {"type": "integer"}, "limit": {"type": "integer", "minimum": 1, "maximum": 50}},
        "required": ["page_id"],
        "additionalProperties": False,
    }

    def run(self, context, page_id, limit=10):
        page = _page(context, page_id)
        perms = page.permissions_for_user(context.user)
        if not (perms.can_edit() or perms.can_publish()):
            msg = f"You may not see the history of “{page.title}”."
            raise ToolError(msg)
        revisions = page.revisions.order_by("-created_at", "-id").select_related("user")[:limit]
        return {
            "page": {"id": page.pk, "title": page.title},
            "revisions": [
                {
                    "id": r.pk,
                    "created_at": r.created_at.isoformat(),
                    "user": r.user.get_username() if r.user else None,
                    "is_live": r.pk == page.live_revision_id,
                    "is_latest": r.pk == page.latest_revision_id,
                    "title": r.content.get("title"),
                }
                for r in revisions
            ],
        }

    def summarize(self, result):
        count = len(result["revisions"])
        return ngettext("%(count)s revision", "%(count)s revisions", count) % {"count": count}


class PreviewPage(Tool):
    name = "preview_page"
    label = gettext_lazy("Show preview")
    description = (
        "Show the user a page as the site renders it, from its latest draft, right in the chat. "
        "Use it whenever the user wants to see a page or a saved draft."
    )
    input_schema = {
        "type": "object",
        "properties": {"page_id": {"type": "integer"}},
        "required": ["page_id"],
        "additionalProperties": False,
    }

    def run(self, context, page_id):
        page = _page(context, page_id)
        perms = page.permissions_for_user(context.user)
        if not (perms.can_edit() or perms.can_publish()):
            msg = f"You may not view the draft of “{page.title}”."
            raise ToolError(msg)
        if not page.is_previewable():
            msg = f"“{page.title}” is a page type without a preview."
            raise ToolError(msg)
        return {
            "title": page.title,
            "preview_url": _preview_url(page),
            "embed_url": _embed_url(page),
            "has_unpublished_changes": page.has_unpublished_changes,
            "live": page.live,
            "shown": "The preview is shown to the user in the chat; don't describe the page again.",
        }

    def summarize(self, result):
        return result["title"]


class AskUser(Tool):
    name = "ask_user"
    label = gettext_lazy("Question")
    description = (
        "Ask the user to choose between 2 to 6 options, shown as buttons; your turn ends here and their "
        "choice comes back as their next message. Use it when a choice is theirs to make, e.g. where a page goes."
    )
    ends_turn = True
    input_schema = {
        "type": "object",
        "properties": {
            "question": {"type": "string", "maxLength": 300},
            "options": {
                "type": "array",
                "items": {"type": "string", "maxLength": 150},
                "minItems": 2,
                "maxItems": 6,
            },
        },
        "required": ["question", "options"],
        "additionalProperties": False,
    }

    def run(self, context, question, options):
        if len(options) < 2:  # noqa: PLR2004
            msg = "Give at least 2 options."
            raise ToolError(msg)
        return {"asked": True}

    def summarize(self, result):
        return ""


PAGE_TOOLS = [
    GetPageHistory,
    PreviewPage,
    AskUser,
    CreatePage,
    EditPage,
    PublishPage,
    UnpublishPage,
    MovePage,
    CopyPage,
    RevertPage,
]
