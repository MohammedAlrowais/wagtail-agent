"""Tools for images, documents and collections. Files come from the chat (``upload:N``)."""

from django.urls import reverse
from django.utils.translation import gettext as _
from django.utils.translation import gettext_lazy
from wagtail.admin.admin_url_finder import AdminURLFinder
from wagtail.documents import get_document_model
from wagtail.images import get_image_model
from wagtail.log_actions import log
from wagtail.models import Collection

from ..agent import uploads
from .base import Prepared
from .base import ToolError
from .base import WriteTool
from .read import _media_policy

KINDS = {"image": get_image_model, "document": get_document_model}


def _collection_policy():
    from wagtail.permissions import collection_permission_policy  # noqa: PLC0415

    return collection_permission_policy


def _target_collection(context, kind, collection_id):
    """The collection to save into, checked for the user's add permission."""
    if collection_id:
        collection = Collection.objects.filter(pk=collection_id).first()
        if collection is None:
            msg = f"No collection with id {collection_id}."
            raise ToolError(msg)
    else:
        collection = uploads.upload_collection()
    # Permissions reach down to child collections, including one created just now. The check is built
    # only now: creating a collection can move its siblings' tree paths.
    allowed = _media_policy(kind).collections_user_has_permission_for(context.user, "add")
    if not allowed.filter(pk=collection.pk).exists():
        msg = f"You may not add {kind}s to the collection “{collection.name}”."
        raise ToolError(msg)
    return collection


def _tags(value):
    if value is None:
        return None
    if not isinstance(value, list) or not all(isinstance(t, str) for t in value):
        msg = "tags must be a list of tag names."
        raise ToolError(msg)
    return [t.strip() for t in value if t.strip()]


MEDIA_PROPERTIES = {
    "title": {"type": "string", "maxLength": 255},
    "collection_id": {"type": "integer", "description": "Leave out for the default uploads collection."},
    "tags": {"type": "array", "items": {"type": "string"}},
}


class _CreateMedia(WriteTool):
    media = ""

    def is_available(self, context):
        return _media_policy(self.media).user_has_permission(context.user, "add")

    def build(self, context, arguments):
        upload = uploads.get_upload(context, uploads.upload_id(arguments["upload"]) or -1, self.media)
        model = KINDS[self.media]()
        if upload.object_id and model._default_manager.filter(pk=upload.object_id).exists():  # noqa: SLF001
            msg = (
                f"upload:{upload.pk} is already in the library as {self.media} id {upload.object_id}. "
                "Use that id instead of adding it again."
            )
            raise ToolError(msg)
        collection = _target_collection(context, self.media, arguments.get("collection_id"))
        obj = model(title=arguments.get("title") or upload.name.rsplit(".", 1)[0], collection=collection)
        obj.uploaded_by_user = context.user
        if self.media == "image" and arguments.get("description") and hasattr(obj, "description"):
            obj.description = arguments["description"]
        return upload, collection, obj, _tags(arguments.get("tags"))

    def prepare(self, context, **arguments):
        upload, collection, obj, tags = self.build(context, arguments)
        rows = [
            {"label": _("File"), "value": upload.name, "assumed": False},
            {"label": _("Title"), "value": obj.title, "assumed": not arguments.get("title")},
            {"label": _("Collection"), "value": collection.name, "assumed": not arguments.get("collection_id")},
        ]
        if getattr(obj, "description", ""):
            rows.append({"label": _("Description (alt text)"), "value": obj.description, "assumed": True})
        if tags:
            rows.append({"label": _("Tags"), "value": ", ".join(tags), "assumed": False})
        title = (_("Add image “%(title)s”") if self.media == "image" else _("Add document “%(title)s”")) % {
            "title": obj.title
        }
        return Prepared(
            title=title,
            rows=rows,
            image_url=reverse("wagtail_agent_upload_file", args=[upload.pk]) if self.media == "image" else "",
        )

    def apply(self, context, arguments, state):
        upload, collection, obj, tags = self.build(context, arguments)
        obj.file = uploads.copy_file(upload)
        if self.media == "image":
            obj._set_image_file_metadata()  # noqa: SLF001 - size and hash, as the admin's upload does
        else:
            obj._set_document_file_metadata()  # noqa: SLF001
        obj.full_clean(exclude=["file"])
        obj.save()
        uploads.written(context, obj.file)
        if tags:
            obj.tags.set(tags)
        log(instance=obj, action="wagtail.create", user=context.user)
        upload.object_id = obj.pk
        upload.save(update_fields=["object_id"])
        context.batch[f"upload:{upload.pk}"] = obj
        return {
            "summary": _("Added “%(title)s” (id %(id)s).") % {"title": obj.title, "id": obj.pk},
            "object_id": obj.pk,
            "edit_url": AdminURLFinder(context.user).get_edit_url(obj),
        }


class CreateImage(_CreateMedia):
    name = "create_image"
    label = gettext_lazy("Add image")
    media = "image"
    description = (
        'Prepare adding an image the user dropped in the chat ("upload:N") to the media library. '
        "Give it a clear title and a description that works as alt text (describe what the image shows, "
        "in the page's language). Use the same upload:N in page or snippet fields of this answer to use it there."
    )
    input_schema = {
        "type": "object",
        "properties": {
            "upload": {"type": "string", "description": '"upload:N"'},
            **MEDIA_PROPERTIES,
            "description": {"type": "string", "maxLength": 255, "description": "Alt text."},
        },
        "required": ["upload", "title"],
        "additionalProperties": False,
    }


class CreateDocument(_CreateMedia):
    name = "create_document"
    label = gettext_lazy("Add document")
    media = "document"
    description = (
        'Prepare adding a file the user dropped in the chat ("upload:N") to the documents library. '
        'Link to it from rich text with href="upload:N" only after it exists; in this answer use its upload id.'
    )
    input_schema = {
        "type": "object",
        "properties": {"upload": {"type": "string", "description": '"upload:N"'}, **MEDIA_PROPERTIES},
        "required": ["upload", "title"],
        "additionalProperties": False,
    }


class _EditMedia(WriteTool):
    media = ""

    def is_available(self, context):
        return _media_policy(self.media).user_has_permission(context.user, "change")

    def build(self, context, arguments):
        model = KINDS[self.media]()
        obj = model.objects.filter(pk=arguments["id"]).first()
        policy = _media_policy(self.media)
        if obj is None or not policy.user_has_permission_for_instance(context.user, "change", obj):
            msg = f"No {self.media} with id {arguments['id']} that you may change."
            raise ToolError(msg)
        changes = []
        if arguments.get("title"):
            changes.append((_("Title"), obj.title, arguments["title"]))
            obj.title = arguments["title"]
        if arguments.get("collection_id") and arguments["collection_id"] != obj.collection_id:
            collection = _target_collection(context, self.media, arguments["collection_id"])
            changes.append((_("Collection"), obj.collection.name, collection.name))
            obj.collection = collection
        if "description" in arguments and hasattr(obj, "description"):
            changes.append((_("Description (alt text)"), obj.description, arguments["description"]))
            obj.description = arguments["description"]
        tags = _tags(arguments.get("tags"))
        if tags is not None:
            changes.append((_("Tags"), ", ".join(t.name for t in obj.tags.all()), ", ".join(tags)))
        if not changes:
            msg = "Nothing to change."
            raise ToolError(msg)
        return obj, changes, tags

    def prepare(self, context, **arguments):
        obj, changes, _tags_ = self.build(context, arguments)
        rows = [
            {"label": label, "value": f"{old or '—'} → {new or '—'}", "assumed": False} for label, old, new in changes
        ]
        return Prepared(title=_("Edit “%(title)s”") % {"title": obj.title}, rows=rows)

    def apply(self, context, arguments, state):
        obj, _changes, tags = self.build(context, arguments)
        obj.full_clean(exclude=["file"])
        obj.save()
        if tags is not None:
            obj.tags.set(tags, clear=True)
        log(instance=obj, action="wagtail.edit", user=context.user)
        return {
            "summary": _("Changed “%(title)s”.") % {"title": obj.title},
            "object_id": obj.pk,
            "edit_url": AdminURLFinder(context.user).get_edit_url(obj),
        }


class EditImage(_EditMedia):
    name = "edit_image"
    label = gettext_lazy("Edit image")
    media = "image"
    description = "Prepare changing an image's title, collection, tags or description (alt text)."
    input_schema = {
        "type": "object",
        "properties": {
            "id": {"type": "integer"},
            **MEDIA_PROPERTIES,
            "description": {"type": "string", "maxLength": 255},
        },
        "required": ["id"],
        "additionalProperties": False,
    }


class EditDocument(_EditMedia):
    name = "edit_document"
    label = gettext_lazy("Edit document")
    media = "document"
    description = "Prepare changing a document's title, collection or tags."
    input_schema = {
        "type": "object",
        "properties": {"id": {"type": "integer"}, **MEDIA_PROPERTIES},
        "required": ["id"],
        "additionalProperties": False,
    }


# --- collections ---------------------------------------------------------------------------


def _collection_name(value):
    """A collection name trimmed like the admin's collection form does; it can't be blank."""
    name = value.strip()
    if not name:
        msg = "The collection name can't be blank."
        raise ToolError(msg)
    return name


def _check_sibling(parent, name, collection=None):
    siblings = parent.get_children().filter(name__iexact=name)
    if collection is not None:
        siblings = siblings.exclude(pk=collection.pk)
    if siblings.exists():
        msg = f"“{parent.name}” already has a collection called “{name}”."
        raise ToolError(msg)


class CreateCollection(WriteTool):
    name = "create_collection"
    label = gettext_lazy("Create collection")
    description = "Prepare a new collection (a folder of the media library) under a parent collection."
    input_schema = {
        "type": "object",
        "properties": {"name": {"type": "string", "maxLength": 255}, "parent_id": {"type": "integer"}},
        "required": ["name"],
        "additionalProperties": False,
    }

    def is_available(self, context):
        return _collection_policy().user_has_permission(context.user, "add")

    def check(self, context, arguments):
        parent_id = arguments.get("parent_id") or Collection.get_first_root_node().pk
        parent = (
            _collection_policy().instances_user_has_permission_for(context.user, "add").filter(pk=parent_id).first()
        )
        if parent is None:
            msg = f"You may not add collections under collection {parent_id}."
            raise ToolError(msg)
        name = _collection_name(arguments["name"])
        _check_sibling(parent, name)
        return parent, name

    def prepare(self, context, **arguments):
        parent, name = self.check(context, arguments)
        rows = [
            {"label": _("Name"), "value": name, "assumed": False},
            {"label": _("Under"), "value": parent.name, "assumed": not arguments.get("parent_id")},
        ]
        return Prepared(title=_("Create collection “%(name)s”") % {"name": name}, rows=rows)

    def apply(self, context, arguments, state):
        parent, name = self.check(context, arguments)
        collection = parent.add_child(name=name)
        log(instance=collection, action="wagtail.create", user=context.user)
        return {
            "summary": _("Created collection “%(name)s” (id %(id)s).") % {"name": collection.name, "id": collection.pk},
            "object_id": collection.pk,
        }


class RenameCollection(WriteTool):
    name = "rename_collection"
    label = gettext_lazy("Rename collection")
    description = "Prepare renaming a collection."
    input_schema = {
        "type": "object",
        "properties": {"collection_id": {"type": "integer"}, "name": {"type": "string", "maxLength": 255}},
        "required": ["collection_id", "name"],
        "additionalProperties": False,
    }

    def is_available(self, context):
        return _collection_policy().user_has_permission(context.user, "change")

    def check(self, context, arguments):
        collection = (
            _collection_policy()
            .instances_user_has_permission_for(context.user, "change")
            .filter(pk=arguments["collection_id"])
            .exclude(depth=1)
            .first()
        )
        if collection is None:
            msg = f"No collection {arguments['collection_id']} that you may rename."
            raise ToolError(msg)
        name = _collection_name(arguments["name"])
        _check_sibling(collection.get_parent(), name, collection)
        return collection, name

    def prepare(self, context, **arguments):
        collection, name = self.check(context, arguments)
        rows = [{"label": _("Name"), "value": f"{collection.name} → {name}", "assumed": False}]
        return Prepared(title=_("Rename collection “%(name)s”") % {"name": collection.name}, rows=rows)

    def apply(self, context, arguments, state):
        collection, name = self.check(context, arguments)
        collection.name = name
        collection.save()
        log(instance=collection, action="wagtail.edit", user=context.user)
        return {"summary": _("Renamed the collection to “%(name)s”.") % {"name": collection.name}}


MEDIA_TOOLS = [CreateImage, CreateDocument, EditImage, EditDocument, CreateCollection, RenameCollection]
