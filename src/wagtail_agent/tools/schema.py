"""What the agent knows about a project's models: their admin fields, described and read.

Fields come from each model's admin edit form, so the agent sees exactly the
fields an editor sees (panels, inline panels), with StreamField blocks and
rich-text features spelled out.
"""

import datetime
import decimal

from django.contrib.contenttypes.models import ContentType
from django.db import models
from wagtail.admin.panels import get_edit_handler
from wagtail.blocks import StreamValue
from wagtail.fields import RichTextField
from wagtail.fields import StreamField
from wagtail.models import COMMENTS_RELATION_NAME
from wagtail.models import Page
from wagtail.models import get_page_models
from wagtail.rich_text import RichText
from wagtail.rich_text import features as feature_registry
from wagtail.snippets.models import get_snippet_models

from .. import conf

MAX_BLOCK_DEPTH = 8


def label(model):
    return model._meta.label  # noqa: SLF001


# --- the models the project lets the agent use -------------------------------------------


def _labels(key):
    return {str(name).lower() for name in conf.get(key) or ()}


def is_allowed(model):
    """Whether the project lets the agent use this page or snippet type (INCLUDE_MODELS, EXCLUDE_MODELS)."""
    name = label(model).lower()
    include = _labels("INCLUDE_MODELS")
    return (not include or name in include) and name not in _labels("EXCLUDE_MODELS")


def page_models():
    return [m for m in get_page_models() if is_allowed(m)]


def snippet_models():
    return [m for m in get_snippet_models() if is_allowed(m)]


def _hidden_page_types():
    hidden = [m for m in get_page_models() if not is_allowed(m)]
    return list(ContentType.objects.get_for_models(*hidden, for_concrete_models=False).values()) if hidden else []


def allowed_pages(queryset):
    """``queryset`` without the pages whose type the project keeps from the agent."""
    hidden = _hidden_page_types()
    return queryset.exclude(content_type__in=hidden) if hidden else queryset


def hidden_pages(queryset):
    """The pages of ``queryset`` whose type the project keeps from the agent."""
    hidden = _hidden_page_types()
    return queryset.filter(content_type__in=hidden) if hidden else queryset.none()


def model_instructions(model):
    """The project's instructions for this page or snippet type (MODEL_INSTRUCTIONS), or ""."""
    wanted = label(model).lower()
    for name, text in (conf.get("MODEL_INSTRUCTIONS") or {}).items():
        if str(name).lower() == wanted:
            return str(text or "")
    return ""


def find_model(value):
    """The page or snippet model called ``value`` ("app.Model", case-insensitive), or None.

    Types the project keeps from the agent are not found.
    """
    wanted = (value or "").lower()
    for model in [*page_models(), *snippet_models()]:
        if label(model).lower() == wanted:
            return model
    return None


def is_page_model(model):
    return issubclass(model, Page)


def edit_form_options(model):
    """``{"fields": [...], "formsets": {relation: {"fields": [...]}}}`` of the admin edit form."""
    if is_page_model(model):
        handler = model.get_edit_handler()
    else:
        viewset = getattr(model, "snippet_viewset", None)
        handler = viewset.get_edit_handler() if viewset else get_edit_handler(model)
    options = handler.get_form_options()
    # Wagtail's reviewer comments are an inline formset on the page form; the agent must never
    # replace them (an empty list would delete every comment).
    formsets = {
        relation: formset
        for relation, formset in (options.get("formsets") or {}).items()
        if relation != COMMENTS_RELATION_NAME
    }
    return {"fields": list(options.get("fields") or []), "formsets": formsets}


# --- describing --------------------------------------------------------------


def describe_model(model):
    options = edit_form_options(model)
    info = {
        "model": label(model),
        "name": str(model._meta.verbose_name),  # noqa: SLF001
        "kind": "page" if is_page_model(model) else "snippet",
        "fields": [describe_field(model, name) for name in options["fields"] if _has_field(model, name)],
    }
    children = []
    for relation, formset in options["formsets"].items():
        related = _related_model(model, relation)
        if related is None:
            continue
        children.append(
            {
                "name": relation,
                "label": str(related._meta.verbose_name_plural),  # noqa: SLF001
                "type": "list of items",
                "min": formset.get("min_num"),
                "max": formset.get("max_num"),
                "item_fields": [
                    describe_field(related, n) for n in formset.get("fields", []) if _has_field(related, n)
                ],
            }
        )
    if children:
        info["child_items"] = children
    if is_page_model(model):
        info["can_be_created"] = bool(model.is_creatable)
        info["allowed_parent_types"] = [
            label(m) for m in model.allowed_parent_page_models() if m is not Page and is_allowed(m)
        ]
        info["allowed_child_types"] = [label(m) for m in model.allowed_subpage_models() if is_allowed(m)]
        if model.max_count is not None:
            info["max_count"] = model.max_count
    instructions = model_instructions(model)
    if instructions:
        info["instructions"] = instructions
    return info


def _has_field(model, name):
    try:
        model._meta.get_field(name)  # noqa: SLF001
    except Exception:  # noqa: BLE001 - FieldDoesNotExist, or a form-only field
        return False
    return True


def _related_model(model, relation):
    try:
        return model._meta.get_field(relation).related_model  # noqa: SLF001
    except Exception:  # noqa: BLE001
        return None


def describe_field(model, name):
    field = model._meta.get_field(name)  # noqa: SLF001
    info = {"name": name, "label": str(getattr(field, "verbose_name", name))}
    blank = getattr(field, "blank", True)
    info["required"] = not blank
    help_text = str(getattr(field, "help_text", "") or "")
    if help_text:
        info["help"] = help_text
    info.update(_field_type(field))
    if getattr(field, "choices", None):
        info["choices"] = [str(value) for value, _ in field.flatchoices]
    return info


def _field_type(field):  # noqa: PLR0911 - one return per kind of field
    if isinstance(field, StreamField):
        return {"type": "stream", "blocks": describe_block(field.stream_block)["blocks"]}
    if isinstance(field, RichTextField):
        return {"type": "rich text (HTML)", "features": _features(field.features)}
    kind = type(field).__name__
    if kind in ("TaggableManager", "ClusterTaggableManager"):
        return {"type": "tags"}
    if isinstance(field, models.ForeignKey):
        return {"type": "reference", "to": _reference_name(field.related_model)}
    if isinstance(field, models.ManyToManyField) or kind == "ParentalManyToManyField":
        return {"type": "references", "to": _reference_name(field.related_model)}
    if isinstance(field, models.BooleanField):
        return {"type": "boolean"}
    if isinstance(field, models.IntegerField | models.FloatField | models.DecimalField):
        return {"type": "number"}
    if isinstance(field, models.DateTimeField):
        return {"type": "date and time"}
    if isinstance(field, models.DateField):
        return {"type": "date"}
    if isinstance(field, models.URLField):
        return {"type": "url"}
    if isinstance(field, models.EmailField):
        return {"type": "email"}
    if isinstance(field, models.SlugField):
        return {"type": "slug", "max_length": field.max_length}
    if isinstance(field, models.TextField):
        return {"type": "long text"}
    if isinstance(field, models.CharField):
        return {"type": "text", "max_length": field.max_length}
    return {"type": kind}


def _reference_name(model):
    from wagtail.documents import get_document_model  # noqa: PLC0415
    from wagtail.images import get_image_model  # noqa: PLC0415

    if issubclass(model, Page):
        return "page"
    if model is get_image_model():
        return "image"
    if model is get_document_model():
        return "document"
    return label(model)


def _features(features):
    return list(features) if features is not None else list(feature_registry.get_default_features())


def describe_block(block, depth=0):  # noqa: C901, PLR0911 - one branch per kind of block
    from wagtail import blocks  # noqa: PLC0415

    info = {}
    meta = block.meta
    if getattr(meta, "help_text", None):
        info["help"] = str(meta.help_text)
    if depth >= MAX_BLOCK_DEPTH:
        return {**info, "type": type(block).__name__}
    if isinstance(block, blocks.StreamBlock):
        info.update(
            {"type": "stream", "blocks": {n: describe_block(b, depth + 1) for n, b in block.child_blocks.items()}}
        )
        for attr in ("min_num", "max_num"):
            if getattr(meta, attr, None) is not None:
                info[attr.replace("_num", "")] = getattr(meta, attr)
        return info
    if isinstance(block, blocks.ListBlock):
        return {**info, "type": "list", "item": describe_block(block.child_block, depth + 1)}
    if isinstance(block, blocks.StructBlock):
        return {
            **info,
            "type": "struct",
            "fields": {n: describe_block(b, depth + 1) for n, b in block.child_blocks.items()},
        }
    if isinstance(block, blocks.RichTextBlock):
        return {**info, "type": "rich text (HTML)", "features": _features(block.features), "required": block.required}
    if isinstance(block, blocks.ChoiceBlock | blocks.MultipleChoiceBlock):
        choices = [str(value) for value, _ in block.field.choices if value != ""]
        return {**info, "type": "choice", "choices": choices, "required": block.required}
    name = type(block).__name__
    simple = {
        "CharBlock": "text",
        "TextBlock": "long text",
        "EmailBlock": "email",
        "URLBlock": "url",
        "IntegerBlock": "number",
        "FloatBlock": "number",
        "DecimalBlock": "number",
        "BooleanBlock": "boolean",
        "DateBlock": "date",
        "DateTimeBlock": "date and time",
        "TimeBlock": "time",
        "RawHTMLBlock": "raw html",
        "ImageChooserBlock": "image id",
        "ImageBlock": "image (id and alt text)",
        "DocumentChooserBlock": "document id",
        "PageChooserBlock": "page id",
        "SnippetChooserBlock": "snippet id",
        "EmbedBlock": "embed url",
        "StaticBlock": "static (no value)",
    }
    info["type"] = simple.get(name, name)
    if name == "SnippetChooserBlock":
        info["to"] = label(block.target_model)
    max_length = getattr(getattr(block, "field", None), "max_length", None)
    if max_length:
        info["max_length"] = max_length
    if hasattr(block, "required") and name != "StaticBlock":
        info["required"] = block.required
    return info


# --- reading values -------------------------------------------------------------


def serialize(obj, model=None):
    """The admin-editable values of ``obj`` (a page or snippet), JSON-ready."""
    model = model or type(obj)
    options = edit_form_options(model)
    data = {name: value_of(obj, name) for name in options["fields"] if _has_field(model, name)}
    for relation, formset in options["formsets"].items():
        manager = getattr(obj, relation, None)
        if manager is None:
            continue
        related = _related_model(model, relation)
        data[relation] = [
            {"id": child.pk, **{n: value_of(child, n) for n in formset.get("fields", []) if _has_field(related, n)}}
            for child in manager.all()
        ]
    return data


def value_of(obj, name):  # noqa: PLR0911
    field = obj._meta.get_field(name)  # noqa: SLF001
    kind = type(field).__name__
    if kind in ("TaggableManager", "ClusterTaggableManager"):
        return [tag.name for tag in getattr(obj, name).all()]
    if isinstance(field, models.ForeignKey):
        target = getattr(obj, name)
        return None if target is None else {"id": target.pk, "title": str(target)}
    if isinstance(field, models.ManyToManyField) or kind == "ParentalManyToManyField":
        return [{"id": item.pk, "title": str(item)} for item in getattr(obj, name).all()]
    return to_json(getattr(obj, name))


def to_json(value):  # noqa: PLR0911
    if isinstance(value, StreamValue):
        return [dict(item) for item in value.raw_data]
    if isinstance(value, RichText):
        return value.source
    if isinstance(value, datetime.datetime | datetime.date | datetime.time):
        return value.isoformat()
    if isinstance(value, decimal.Decimal):
        return str(value)
    if isinstance(value, str | int | float | bool) or value is None:
        return value
    if isinstance(value, list | tuple):
        return [to_json(v) for v in value]
    if isinstance(value, dict):
        return {k: to_json(v) for k, v in value.items()}
    return str(value)
