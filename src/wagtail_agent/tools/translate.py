"""Translation through wagtail-autotranslate; offered only when it is installed.

The engine chain, glossary, length limits and review status of autotranslate
all apply unchanged. Translations run when the card is confirmed.
"""

import functools
import logging
import re
from importlib import metadata

from django.apps import apps
from django.utils.translation import gettext as _
from django.utils.translation import gettext_lazy
from wagtail.models import DraftStateMixin
from wagtail.permission_policies import ModelPermissionPolicy

from .base import Prepared
from .base import ToolError
from .base import WriteTool

logger = logging.getLogger(__name__)

MAX_TRANSLATIONS = 10
# The oldest wagtail-autotranslate with the API used here (translate_object(publish=...), snippet_models).
MIN_AUTOTRANSLATE = (0, 3)


def installed():
    return apps.is_installed("wagtail_autotranslate") and _recent_enough()


@functools.cache
def _recent_enough():
    try:
        version = metadata.version("wagtail-autotranslate")
    except metadata.PackageNotFoundError:
        return True  # not installed as a distribution (e.g. a copy in the project): trust it
    numbers = tuple(int(m.group()) if (m := re.match(r"\d+", part)) else 0 for part in version.split(".")[:2])
    if numbers < MIN_AUTOTRANSLATE:
        logger.warning(
            "wagtail-agent: wagtail-autotranslate %s is too old; the translate tools need %s or newer.",
            version,
            ".".join(map(str, MIN_AUTOTRANSLATE)),
        )
        return False
    return True


def _service():
    from wagtail_autotranslate import conf  # noqa: PLC0415
    from wagtail_autotranslate import service  # noqa: PLC0415

    return service, conf


def _targets(obj, codes):
    service, _conf = _service()
    targets = service.target_locales(obj.locale)
    if codes:
        wanted = {c.lower() for c in codes}
        unknown = wanted - {t.language_code.lower() for t in targets}
        if unknown:
            languages = [t.language_code for t in targets]
            msg = f"Can't translate into {sorted(unknown)}; the target languages are {languages}."
            raise ToolError(msg)
        targets = [t for t in targets if t.language_code.lower() in wanted]
    if not targets:
        msg = "There is no other language to translate into."
        raise ToolError(msg)
    return targets


def _rows(obj, targets):
    rows = []
    for locale in targets:
        existing = obj.get_translation_or_none(locale)
        rows.append(
            {
                "label": str(locale.get_display_name()),
                "value": _("Update the existing translation") if existing else _("Create the translation"),
                "assumed": False,
            }
        )
    return rows


def _outcome(results):
    lines = []
    for locale, result in results:
        status = getattr(result, "status", "")
        message = getattr(result, "message", "") or ""
        lines.append(f"{locale.get_display_name()}: {status}" + (f" ({message})" if message else ""))
    return "; ".join(lines)


def _summary(title, results):
    """The result line of a confirmed translation. Fails the card when no language could be translated."""
    values = {"title": title, "outcome": _outcome(results)}
    failed = [result for _locale, result in results if getattr(result, "status", "") == "failed"]
    if len(failed) == len(results):
        raise ToolError(_("Translating “%(title)s” failed: %(outcome)s.") % values)
    if failed:
        return _("Translated “%(title)s”, but not into every language: %(outcome)s.") % values
    return _("Translated “%(title)s”: %(outcome)s.") % values


TRANSLATE_PROPERTIES = {
    "locales": {
        "type": "array",
        "items": {"type": "string"},
        "description": "Language codes to translate into; leave out for all target languages.",
    },
    "publish": {
        "type": "boolean",
        "description": "Publish the translations; leave out to follow the site's auto-translation options.",
    },
}


class TranslatePage(WriteTool):
    name = "translate_page"
    label = gettext_lazy("Translate page")
    description = (
        "Prepare machine translation of a live page into the site's other languages, with the site's "
        "auto-translation settings (engines, glossary). Existing translations are updated. At most 10 "
        "translations per card; each can take a while."
    )
    input_schema = {
        "type": "object",
        "properties": {"page_id": {"type": "integer"}, **TRANSLATE_PROPERTIES},
        "required": ["page_id"],
        "additionalProperties": False,
    }

    def is_available(self, context):
        if not installed():
            return False
        from wagtail.permission_policies.pages import PagePermissionPolicy  # noqa: PLC0415

        return PagePermissionPolicy().user_has_permission(context.user, "publish")

    def check(self, context, arguments):
        from .pages import _page  # noqa: PLC0415

        service, conf = _service()
        page = _page(context, arguments["page_id"])
        # The same rules as the page's Auto-translate button.
        if not page.permissions_for_user(context.user).can_publish():
            msg = f"You may not publish “{page.title}”, so you can't auto-translate it."
            raise ToolError(msg)
        if not page.live or not service.is_source(page):
            msg = "Only published pages in the source language can be auto-translated."
            raise ToolError(msg)
        if conf.is_object_excluded(page):
            msg = f"“{page.title}” is excluded from auto-translation."
            raise ToolError(msg)
        targets = _targets(page, arguments.get("locales"))
        if len(targets) > MAX_TRANSLATIONS:
            msg = f"At most {MAX_TRANSLATIONS} translations per card; name the languages."
            raise ToolError(msg)
        parent = page.get_parent()
        missing = [
            t.get_display_name() for t in targets if parent.depth > 1 and parent.get_translation_or_none(t) is None
        ]
        if missing:
            msg = (
                f"The parent page “{parent.title}” has no {', '.join(missing)} version yet, so this page can't be "
                "translated into it. Translate the parent first (or sync the page tree)."
            )
            raise ToolError(msg)
        for locale in targets:
            self.check_target(context, page, parent, locale, arguments.get("publish"))
        return page, targets

    def check_target(self, context, page, parent, locale, publish):
        """Respect locks on an existing translation; publishing needs publish permission there."""
        existing = page.get_translation_or_none(locale)
        if existing is not None:
            lock = existing.get_lock()
            if lock and lock.for_user(context.user):
                msg = f"The {locale.get_display_name()} translation is locked: {lock.get_message(context.user)}"
                raise ToolError(msg)
            may_publish = existing.permissions_for_user(context.user).can_publish()
        else:
            target_parent = parent.get_translation_or_none(locale) if parent.depth > 1 else parent
            may_publish = target_parent.permissions_for_user(context.user).can_publish_subpage()
        if publish and not may_publish:
            msg = (
                f"You may not publish in the {locale.get_display_name()} pages, so the translation can't be "
                "published; leave out publish or set it to false."
            )
            raise ToolError(msg)

    def prepare(self, context, **arguments):
        page, targets = self.check(context, arguments)
        rows = [{"label": _("Page"), "value": f"{page.title} ({page.locale.get_display_name()})", "assumed": False}]
        rows += _rows(page, targets)
        if "publish" in arguments:
            rows.append(
                {
                    "label": _("Then"),
                    "value": _("Publish the translations") if arguments["publish"] else _("Save them as drafts"),
                    "assumed": False,
                }
            )
        return Prepared(
            title=_("Translate “%(title)s”") % {"title": page.title},
            rows=rows,
            warnings=[_("Each translation can take up to a minute; the answer appears when they are done.")],
            translations=len(targets),
        )

    def apply(self, context, arguments, state):
        service, _conf = _service()
        page, targets = self.check(context, arguments)
        results = [
            (locale, service.translate_object(page, locale, user=context.user, publish=arguments.get("publish")))
            for locale in targets
        ]
        return {"summary": _summary(page.title, results), "object_id": page.pk}


class TranslateSnippet(WriteTool):
    name = "translate_snippet"
    label = gettext_lazy("Translate snippet")
    description = "Prepare machine translation of a snippet into the site's other languages (types set up for it)."
    input_schema = {
        "type": "object",
        "properties": {"model": {"type": "string"}, "id": {"type": "integer"}, **TRANSLATE_PROPERTIES},
        "required": ["model", "id"],
        "additionalProperties": False,
    }

    def is_available(self, context):
        if not installed():
            return False
        _service_, conf = _service()
        from . import schema  # noqa: PLC0415

        return any(
            schema.is_allowed(m) and ModelPermissionPolicy(m).user_has_permission(context.user, "change")
            for m in conf.snippet_models()
        )

    def check(self, context, arguments):
        service, conf = _service()
        from . import schema  # noqa: PLC0415

        model = schema.find_model(arguments["model"])
        if model is None or model not in conf.snippet_models():
            msg = f"{arguments['model']} snippets aren't set up for auto-translation."
            raise ToolError(msg)
        obj = model._default_manager.filter(pk=arguments["id"]).first()  # noqa: SLF001
        if obj is None or not ModelPermissionPolicy(model).user_has_permission_for_instance(
            context.user, "change", obj
        ):
            msg = f"No {arguments['model']} with id {arguments['id']} that you may change."
            raise ToolError(msg)
        if not service.is_source(obj) or conf.is_object_excluded(obj):
            msg = "Only snippets in the source language can be auto-translated."
            raise ToolError(msg)
        targets = _targets(obj, arguments.get("locales"))
        if len(targets) > MAX_TRANSLATIONS:
            raise ToolError(f"At most {MAX_TRANSLATIONS} translations per card.")
        policy = ModelPermissionPolicy(model)
        if not policy.user_has_permission(context.user, "add") and any(
            obj.get_translation_or_none(t) is None for t in targets
        ):
            msg = f"You may not add {arguments['model']} snippets, so missing translations can't be created."
            raise ToolError(msg)
        publish = arguments.get("publish")
        if issubclass(model, DraftStateMixin) and not policy.user_has_permission(context.user, "publish"):
            if publish:
                msg = f"You may not publish {arguments['model']} snippets; leave out publish or set it to false."
                raise ToolError(msg)
            publish = False  # not the site's options either: they may say publish
        return obj, targets, publish

    def prepare(self, context, **arguments):
        obj, targets, _publish = self.check(context, arguments)
        rows = [{"label": _("Snippet"), "value": str(obj), "assumed": False}, *_rows(obj, targets)]
        return Prepared(title=_("Translate “%(title)s”") % {"title": obj}, rows=rows, translations=len(targets))

    def apply(self, context, arguments, state):
        service, _conf = _service()
        obj, targets, publish = self.check(context, arguments)
        results = [
            (locale, service.translate_object(obj, locale, user=context.user, publish=publish)) for locale in targets
        ]
        return {"summary": _summary(obj, results)}


TRANSLATE_TOOLS = [TranslatePage, TranslateSnippet]
