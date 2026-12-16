"""Turning the model's JSON into field values, checked the way the admin checks them.

Every problem is collected with its path (``fields.content[2].card.heading``)
so the model can fix all of them in one go.
"""

import datetime
import re
from html import escape
from html import unescape
from html.parser import HTMLParser

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import models
from django.utils import timezone
from django.utils.html import strip_tags
from django.utils.text import Truncator
from django.utils.text import slugify
from django.utils.translation import gettext as _
from django.utils.translation import ngettext
from wagtail.admin.rich_text.converters.contentstate import ContentstateConverter
from wagtail.blocks import StreamValue
from wagtail.fields import RichTextField
from wagtail.fields import StreamField
from wagtail.models import Page
from wagtail.rich_text import RichText
from wagtail.rich_text import features as feature_registry

from . import schema
from .base import ToolError

# "[confirm: what is missing]", however it is cased or spaced.
CONFIRM_RE = re.compile(r"\[\s*confirm\s*:\s*([^\[\]]{1,500}?)\s*\]", re.IGNORECASE)
# Enough to block publishing, even when the closing bracket is missing.
CONFIRM_START = re.compile(r"\[\s*confirm\s*:", re.IGNORECASE)
LINK = re.compile(r"""<a\s+([^>]*?)href=(["'])(page|document):(\d+)\2([^>]*)>""", re.IGNORECASE)


class ContentErrors(ToolError):
    def __init__(self, errors):
        self.errors = list(errors)
        super().__init__("The content has problems; fix all of them and call the tool again:\n- " + "\n- ".join(errors))


# --- rich text ---------------------------------------------------------------------


def clean_rich_text(html, features, context, path, errors):
    """The model's HTML, cut down to ``features`` and stored in Wagtail's format.

    Links to pages and documents are written ``href="page:12"`` / ``href="document:5"``.
    """
    features = list(features) if features is not None else list(feature_registry.get_default_features())
    if not isinstance(html, str):
        errors.append(f"{path}: must be an HTML string")
        return ""

    def link(match):
        kind, ref = match.group(3), int(match.group(4))
        if kind == "page":
            if not Page.objects.filter(pk=ref).exists():
                errors.append(f"{path}: there is no page with id {ref}")
            return f'<a {match.group(1)}linktype="page" id="{ref}"{match.group(5)}>'
        from .read import _media_policy  # noqa: PLC0415

        # As the document chooser: only documents the user may choose.
        documents = _media_policy("document").instances_user_has_any_permission_for(context.user, ["choose"])
        if not documents.filter(pk=ref).exists():
            errors.append(f"{path}: there is no document with id {ref} that you can use")
        return f'<a {match.group(1)}linktype="document" id="{ref}"{match.group(5)}>'

    html = well_formed(LINK.sub(link, html))
    converter = ContentstateConverter(features)
    # The same round trip as saving from the Draftail editor: anything the
    # field doesn't allow (a heading level, an image) is dropped.
    try:
        return converter.to_database_format(converter.from_database_format(html))
    except (AssertionError, ValueError, KeyError) as exc:
        errors.append(f"{path}: the HTML could not be read ({exc}); use simple, well-formed HTML")
        return ""


VOID = {"br", "hr", "img", "input", "meta", "link", "wbr", "source", "col", "area", "base", "embed", "track"}
DROPPED = {"script", "style", "iframe", "object", "template", "noscript", "svg", "math"}


class _WellFormed(HTMLParser):
    """Re-write HTML with every tag closed; drop scripts and void tags other than br and hr."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.out, self.stack, self.skipping = [], [], 0

    def handle_starttag(self, tag, attrs):
        if tag in DROPPED:
            self.skipping += 1
            return
        if self.skipping:
            return
        attributes = "".join(f' {k}="{escape(v or "")}"' for k, v in attrs)
        if tag in VOID:
            if tag in ("br", "hr"):
                self.out.append(f"<{tag}/>")
            return
        self.out.append(f"<{tag}{attributes}>")
        self.stack.append(tag)

    def handle_startendtag(self, tag, attrs):
        if tag in ("br", "hr") and not self.skipping:
            self.out.append(f"<{tag}/>")

    def handle_endtag(self, tag):
        if tag in DROPPED:
            self.skipping = max(0, self.skipping - 1)
            return
        if self.skipping or tag not in self.stack:
            return
        while self.stack:
            open_tag = self.stack.pop()
            self.out.append(f"</{open_tag}>")
            if open_tag == tag:
                break

    def handle_data(self, data):
        if not self.skipping:
            self.out.append(escape(data, quote=False))

    def result(self):
        self.close()
        return "".join(self.out) + "".join(f"</{tag}>" for tag in reversed(self.stack))


def well_formed(html):
    parser = _WellFormed()
    parser.feed(html)
    return parser.result()


# --- StreamField ---------------------------------------------------------------------


def _single_value_blocks():
    """Blocks whose value is one plain value: a JSON object or list there is a mistake."""
    from wagtail import blocks  # noqa: PLC0415

    return (
        blocks.CharBlock,
        blocks.TextBlock,
        blocks.EmailBlock,
        blocks.URLBlock,
        blocks.RegexBlock,
        blocks.IntegerBlock,
        blocks.FloatBlock,
        blocks.DecimalBlock,
        blocks.BooleanBlock,
        blocks.DateBlock,
        blocks.TimeBlock,
        blocks.DateTimeBlock,
        blocks.ChoiceBlock,
    )


def clean_stream_raw(block, raw, path, context, errors):  # noqa: C901, PLR0911, PLR0912 - one branch per kind of block
    """Check and normalise raw StreamField JSON before ``to_python``."""
    from wagtail import blocks  # noqa: PLC0415

    if isinstance(block, blocks.StreamBlock):
        if not isinstance(raw, list):
            errors.append(f"{path}: must be a list of {{type, value}} blocks")
            return []
        out = []
        for index, item in enumerate(raw):
            item_path = f"{path}[{index}]"
            if not isinstance(item, dict) or "type" not in item:
                errors.append(f"{item_path}: must be {{type, value}}")
                continue
            child = block.child_blocks.get(item["type"])
            if child is None:
                errors.append(
                    f"{item_path}: unknown block type {item['type']!r}; use one of {list(block.child_blocks)}"
                )
                continue
            value = clean_stream_raw(child, item.get("value"), f"{item_path}.{item['type']}", context, errors)
            out.append({"type": item["type"], "value": value, **({"id": item["id"]} if item.get("id") else {})})
        return out
    if isinstance(block, blocks.ListBlock):
        if not isinstance(raw, list):
            errors.append(f"{path}: must be a list")
            return []
        items = [item.get("value") if isinstance(item, dict) and item.get("type") == "item" else item for item in raw]
        return [
            clean_stream_raw(block.child_block, item, f"{path}[{i}]", context, errors) for i, item in enumerate(items)
        ]
    if isinstance(block, blocks.StructBlock):
        if not isinstance(raw, dict):
            errors.append(f"{path}: must be an object with {list(block.child_blocks)}")
            return {}
        for name in raw:
            if name not in block.child_blocks:
                errors.append(f"{path}.{name}: not a field of this block; fields: {list(block.child_blocks)}")
        return {
            name: clean_stream_raw(child, raw.get(name), f"{path}.{name}", context, errors)
            for name, child in block.child_blocks.items()
            if name in raw
        }
    if isinstance(block, _single_value_blocks()) and isinstance(raw, dict | list):
        errors.append(f"{path}: must be a single value, not {'a list' if isinstance(raw, list) else 'an object'}")
        return None
    if isinstance(block, blocks.RichTextBlock):
        return clean_rich_text(raw or "", block.features, context, path, errors) if raw else ""
    name = type(block).__name__
    if name in ("ImageChooserBlock", "DocumentChooserBlock", "PageChooserBlock", "SnippetChooserBlock"):
        if raw in (None, ""):
            return None
        target_model = getattr(block, "target_model", None)
        if target_model is None:
            return _ref_id(raw)
        target = resolve_reference(target_model, raw, context, path, errors)
        return target.pk if target is not None else None
    if name == "ImageBlock" and isinstance(raw, dict | int | str):
        # Wagtail 6.3+: {"image": id, "alt_text": "...", "decorative": false}
        data = {"image": raw} if not isinstance(raw, dict) else dict(raw)
        target = resolve_reference(block.child_blocks["image"].target_model, data.get("image"), context, path, errors)
        data["image"] = target.pk if target is not None else None
        return data
    return raw


def stream_errors(error, path, value=None):
    """Readable messages, with paths, from a StreamField ValidationError.

    ``value`` is the value that was checked, used to name block types in the path.
    """
    out = []
    block_errors = getattr(error, "block_errors", None)
    if block_errors:
        items = block_errors.items() if isinstance(block_errors, dict) else enumerate(block_errors)
        for key, child in items:
            if child is None:
                continue
            child_value = _child(value, key)
            if isinstance(key, int):
                child_path = f"{path}[{key}]"
                block_type = getattr(_item(value, key), "block_type", None)
                if block_type:
                    child_path += f".{block_type}"
            else:
                child_path = f"{path}.{key}"
            out.extend(stream_errors(child, child_path, child_value))
    non_block = getattr(error, "non_block_errors", None)
    if non_block:
        out.extend(f"{path}: {message}" for message in getattr(non_block, "messages", non_block))
    if not out:
        out.extend(f"{path}: {message}" for message in getattr(error, "messages", [str(error)]))
    return out


def _item(value, key):
    try:
        return value[key]
    except (TypeError, KeyError, IndexError):
        return None


def _child(value, key):
    item = _item(value, key)
    return getattr(item, "value", item) if isinstance(value, StreamValue) else item


# --- references ---------------------------------------------------------------------


def _ref_id(value):
    if isinstance(value, dict):
        value = value.get("id")
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str) and value.strip().isdigit():
        return int(value)
    return None


def resolve_reference(model, value, context, path, errors):
    """The object ``value`` (an id, {"id"}, or "upload:N" for a file dropped in the chat) points to."""
    from ..agent import uploads  # noqa: PLC0415

    upload_pk = uploads.upload_id(value)
    if upload_pk is not None:
        try:
            return uploads.resolve(context, upload_pk, model)
        except ToolError as exc:
            errors.append(f"{path}: {exc}")
            return None
    return _check_reference(model, _ref_id(value), context, path, errors)


def _check_reference(model, ref, context, path, errors):
    """The object ``ref`` points to, if it exists and the user may use it."""
    from wagtail.documents import get_document_model  # noqa: PLC0415
    from wagtail.images import get_image_model  # noqa: PLC0415

    from .read import _media_policy  # noqa: PLC0415

    if ref is None:
        errors.append(f"{path}: must be an id")
        return None
    if issubclass(model, Page):
        # The field's own page type, so a page of another type is not found.
        target = model.objects.filter(pk=ref).first()
    elif model in (get_image_model(), get_document_model()):
        kind = "image" if model is get_image_model() else "document"
        target = (
            _media_policy(kind).instances_user_has_any_permission_for(context.user, ["choose"]).filter(pk=ref).first()
        )
    else:
        target = model._default_manager.filter(pk=ref).first()  # noqa: SLF001
    if target is None:
        errors.append(f"{path}: there is no {model._meta.verbose_name} with id {ref} that you can use")  # noqa: SLF001
    return target


# --- fields --------------------------------------------------------------------------


def set_fields(instance, values, context, errors, prefix="fields"):
    """Set ``values`` (field name -> JSON) on ``instance``. Returns the names set."""
    model = type(instance)
    options = schema.edit_form_options(model)
    allowed = [n for n in options["fields"] if schema._has_field(model, n)]  # noqa: SLF001
    if not isinstance(values, dict):
        errors.append(f"{prefix}: must be an object of field name -> value")
        return []
    done = []
    for name, value in values.items():
        path = f"{prefix}.{name}"
        if name not in allowed:
            errors.append(f"{path}: not an editable field of {schema.label(model)}; fields: {allowed}")
            continue
        try:
            set_field(instance, model._meta.get_field(name), value, context, path, errors)  # noqa: SLF001
            done.append(name)
        except (ValidationError, ValueError, TypeError) as exc:
            errors.extend(f"{path}: {m}" for m in getattr(exc, "messages", [str(exc)]))
    return done


def set_field(instance, field, value, context, path, errors):  # noqa: C901, PLR0912
    name = field.name
    kind = type(field).__name__
    if isinstance(field, StreamField):
        block = field.stream_block
        raw = clean_stream_raw(block, value if value is not None else [], path, context, errors)
        stream = block.to_python(raw)
        try:
            # As the admin form: keep the cleaned values ("false" -> False, "7" -> 7).
            stream = block.clean(stream)
        except ValidationError as exc:
            errors.extend(stream_errors(exc, path, stream))
        setattr(instance, name, stream)
    elif isinstance(field, RichTextField):
        setattr(instance, name, clean_rich_text(value or "", field.features, context, path, errors) if value else "")
    elif kind in ("TaggableManager", "ClusterTaggableManager"):
        if not isinstance(value, list) or not all(isinstance(t, str) for t in value):
            errors.append(f"{path}: must be a list of tag names")
            return
        getattr(instance, name).set(value)
    elif isinstance(field, models.ForeignKey):
        if value in (None, ""):
            setattr(instance, name, None)
            return
        target = resolve_reference(field.related_model, value, context, path, errors)
        if target is not None:
            setattr(instance, name, target)
    elif isinstance(field, models.ManyToManyField) or kind == "ParentalManyToManyField":
        if kind != "ParentalManyToManyField":
            errors.append(f"{path}: this field can't be set by the agent yet")
            return
        if not isinstance(value, list):
            errors.append(f"{path}: must be a list of ids")
            return
        targets = [
            resolve_reference(field.related_model, v, context, f"{path}[{i}]", errors) for i, v in enumerate(value)
        ]
        setattr(instance, name, [t for t in targets if t is not None])
    else:
        python = field.to_python(value)
        if isinstance(python, datetime.datetime) and timezone.is_naive(python) and settings.USE_TZ:
            python = timezone.make_aware(python)
        setattr(instance, name, python)


def set_child_items(instance, values, context, errors):
    """Replace inline-panel lists (``{"faqs": [{...}, ...]}``). Returns the relations set."""
    model = type(instance)
    formsets = schema.edit_form_options(model)["formsets"]
    if not isinstance(values, dict):
        errors.append("child_items: must be an object of relation name -> list of items")
        return []
    done = []
    for relation, items in values.items():
        path = f"child_items.{relation}"
        if relation not in formsets:
            errors.append(f"{path}: not a list of items on {schema.label(model)}; lists: {list(formsets)}")
            continue
        if not isinstance(items, list):
            errors.append(f"{path}: must be a list")
            continue
        related = model._meta.get_field(relation).related_model  # noqa: SLF001
        fields = formsets[relation].get("fields", [])
        children = []
        for index, item in enumerate(items):
            child = related()
            item = {k: v for k, v in (item or {}).items() if k != "id"} if isinstance(item, dict) else item
            unknown = [k for k in item or {} if k not in fields] if isinstance(item, dict) else []
            if unknown:
                errors.append(f"{path}[{index}]: unknown fields {unknown}; fields: {fields}")
            set_fields_simple(child, item, fields, context, errors, f"{path}[{index}]")
            if hasattr(child, "sort_order"):
                child.sort_order = index
            children.append(child)
        for bound in ("min_num", "max_num"):
            limit = formsets[relation].get(bound)
            if limit is not None and (len(children) < limit if bound == "min_num" else len(children) > limit):
                errors.append(f"{path}: needs {'at least' if bound == 'min_num' else 'at most'} {limit} items")
        setattr(instance, relation, children)
        done.append(relation)
    return done


def set_fields_simple(instance, values, allowed, context, errors, prefix):
    if not isinstance(values, dict):
        errors.append(f"{prefix}: must be an object")
        return
    for name, value in values.items():
        if name in allowed and schema._has_field(type(instance), name):  # noqa: SLF001
            try:
                set_field(instance, type(instance)._meta.get_field(name), value, context, f"{prefix}.{name}", errors)  # noqa: SLF001
            except (ValidationError, ValueError, TypeError) as exc:
                errors.extend(f"{prefix}.{name}: {m}" for m in getattr(exc, "messages", [str(exc)]))


def validate_instance(instance, errors, exclude=(), prefix="fields"):
    """The model's own validation, as the admin form would run it."""
    try:
        instance.full_clean(exclude=list(exclude))
    except ValidationError as exc:
        for name, messages in exc.message_dict.items():
            where = prefix if name == "__all__" else f"{prefix}.{name}"
            errors.extend(f"{where}: {m}" for m in messages)


def validate_schedule(instance, errors, prefix="fields"):
    """The admin form's checks of go_live_at and expire_at, which the model doesn't make."""
    go_live_at, expire_at = getattr(instance, "go_live_at", None), getattr(instance, "expire_at", None)
    if go_live_at and expire_at and go_live_at > expire_at:
        errors.append(f"{prefix}.go_live_at: Go live date/time must be before expiry date/time")
    if expire_at and expire_at < timezone.now():
        errors.append(f"{prefix}.expire_at: Expiry date/time must be in the future.")


def validate_children(instance, relations, errors):
    for relation in relations:
        for index, child in enumerate(getattr(instance, relation).all()):
            parental = [f.name for f in child._meta.get_fields() if type(f).__name__ == "ParentalKey"]  # noqa: SLF001
            validate_instance(child, errors, exclude=parental, prefix=f"child_items.{relation}[{index}]")


# --- pages in the tree --------------------------------------------------------------------


def position_under(page, parent):
    """Give an unsaved page a place under ``parent``, as Wagtail's own preview does."""
    page.depth = parent.depth + 1
    if parent.is_leaf():
        page.path = page._get_path(parent.path, page.depth, 1)  # noqa: SLF001
    else:
        page.path = parent.get_last_child()._inc_path()  # noqa: SLF001
    page.locale_id = parent.locale_id
    page.set_url_path(parent)


def unique_slug(title, parent, exclude_id=None):
    allow_unicode = getattr(settings, "WAGTAIL_ALLOW_UNICODE_SLUGS", True)
    base = slugify(title, allow_unicode=allow_unicode)[:240] or "page"
    siblings = set(parent.get_children().exclude(pk=exclude_id).values_list("slug", flat=True))
    slug, number = base, 2
    while slug in siblings:
        slug = f"{base}-{number}"
        number += 1
    return slug


# --- describing a change ---------------------------------------------------------------------


def has_confirm_marker(value):
    if isinstance(value, str):
        # Also as stored: rich text turns "&#91;confirm: …]" into "[confirm: …]".
        return bool(CONFIRM_START.search(value) or CONFIRM_START.search(unescape(value)))
    if isinstance(value, dict):
        return any(has_confirm_marker(v) for v in value.values())
    if isinstance(value, list | tuple):
        return any(has_confirm_marker(v) for v in value)
    return False


def describe_value(instance, name):  # noqa: PLR0911
    """A short, readable value for a card."""
    model = type(instance)
    field = model._meta.get_field(name)  # noqa: SLF001
    value = getattr(instance, name)
    kind = type(field).__name__
    if isinstance(value, StreamValue):
        kinds = [child.block_type for child in value]
        if not kinds:
            return "—"
        return ngettext("%(count)s block: %(kinds)s", "%(count)s blocks: %(kinds)s", len(kinds)) % {
            "count": len(kinds),
            "kinds": ", ".join(kinds),
        }
    if isinstance(field, RichTextField) or isinstance(value, RichText):
        source = value.source if isinstance(value, RichText) else value
        return Truncator(strip_tags(source or "")).chars(160) or "—"
    if kind in ("TaggableManager", "ClusterTaggableManager"):
        return ", ".join(t.name for t in value.all()) or "—"
    if isinstance(field, models.ManyToManyField) or kind == "ParentalManyToManyField":
        return ", ".join(str(v) for v in value.all()) or "—"
    if isinstance(value, bool):
        return _("Yes") if value else _("No")
    if isinstance(value, datetime.datetime):
        return timezone.localtime(value).strftime("%Y-%m-%d %H:%M") if timezone.is_aware(value) else value.isoformat()
    if isinstance(value, datetime.date):
        return value.isoformat()
    if value in (None, ""):
        return "—"
    if getattr(field, "choices", None):
        return str(dict(field.flatchoices).get(value, value))
    return Truncator(str(value)).chars(160)


def rows_for(instance, names, relations=(), assumed=()):
    model = type(instance)
    rows = []
    for name in names:
        field = model._meta.get_field(name)  # noqa: SLF001
        rows.append(
            {
                "label": str(getattr(field, "verbose_name", name)).capitalize(),
                "value": describe_value(instance, name),
                "assumed": name in assumed,
            }
        )
    for relation in relations:
        count = len(getattr(instance, relation).all())
        label = str(model._meta.get_field(relation).related_model._meta.verbose_name_plural).capitalize()  # noqa: SLF001
        value = ngettext("%(count)s item", "%(count)s items", count) % {"count": count}
        rows.append({"label": label, "value": value, "assumed": relation in assumed})
    return rows
