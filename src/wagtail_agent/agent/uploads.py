"""Files dropped into the chat: checked as the admin checks them, kept until a card uses them."""

import base64
import io
import logging
import re
from pathlib import Path

from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.files.base import ContentFile
from django.utils.translation import gettext as _

from .. import conf
from ..models import AgentUpload
from ..tools.base import ToolError

logger = logging.getLogger(__name__)

UPLOAD_REF = re.compile(r"^upload:(\d+)$")
APPLYING = "__applying__"
WRITTEN = "__written__"
MODEL_IMAGE_SIZE = 1024
MAX_NAME = 200


def image_extensions():
    try:
        from wagtail.images.utils import get_allowed_image_extensions  # noqa: PLC0415 - Wagtail 7+
    except ImportError:
        from wagtail.images.fields import get_allowed_image_extensions  # noqa: PLC0415
    return [e.lower() for e in get_allowed_image_extensions()]


def document_extensions():
    allowed = getattr(settings, "WAGTAILDOCS_EXTENSIONS", None)
    return [e.lower().lstrip(".") for e in allowed] if allowed else None


def save_upload(user, uploaded):
    """Check ``uploaded`` (an UploadedFile) and keep it. Raises ValidationError with a readable message."""
    name = Path(uploaded.name or "file").name
    suffix = Path(name).suffix
    if len(name) > MAX_NAME:
        # Shorten the name, not its extension: the extension says what the file is.
        name = name[: max(MAX_NAME - len(suffix), 1)] + suffix
    extension = suffix.lower().lstrip(".")
    limit = int(conf.get("MAX_UPLOAD_SIZE"))
    if uploaded.size > limit:
        raise ValidationError(
            _("“%(name)s” is too big (the limit is %(mb)s MB).") % {"name": name, "mb": round(limit / 1024 / 1024)}
        )
    if extension in image_extensions():
        from wagtail.images.fields import WagtailImageField  # noqa: PLC0415

        # Wagtail's own checks: format, WAGTAILIMAGES_MAX_UPLOAD_SIZE, pixel limit.
        WagtailImageField().clean(uploaded)
        uploaded.seek(0)
        kind = AgentUpload.Kind.IMAGE
    else:
        allowed = document_extensions()
        if allowed is not None and extension not in allowed:
            raise ValidationError(
                _("“%(name)s” can't be uploaded: allowed file types are %(types)s.")
                % {"name": name, "types": ", ".join(allowed)}
            )
        kind = AgentUpload.Kind.DOCUMENT
    upload = AgentUpload(user=user, kind=kind, name=name, size=uploaded.size)
    if kind == AgentUpload.Kind.IMAGE:
        upload.width, upload.height = _size(uploaded)
        uploaded.seek(0)
    upload.file.save(_stored_name(name), uploaded, save=False)
    upload.save()
    return upload


def _stored_name(name):
    """A short name for storage, so the file path fits its field; ``AgentUpload.name`` keeps the real one."""
    path = Path(name)
    suffix = path.suffix if len(path.suffix) <= 10 else ""
    return path.stem[:50] + suffix


def _size(uploaded):
    try:
        from PIL import Image  # noqa: PLC0415

        with Image.open(uploaded) as image:
            return image.size
    except Exception:  # noqa: BLE001 - SVG and others: no size
        return None, None


def model_image(upload):
    """``(media_type, base64)`` of an uploaded image, at most 1024px, for the model; None if it can't."""
    if upload.kind != AgentUpload.Kind.IMAGE or not conf.get("SEND_IMAGES_TO_MODEL"):
        return None
    try:
        from PIL import Image  # noqa: PLC0415

        with upload.file.open("rb") as handle, Image.open(handle) as image:
            image.thumbnail((MODEL_IMAGE_SIZE, MODEL_IMAGE_SIZE))
            if image.mode in ("RGBA", "LA", "PA") or "transparency" in image.info:
                # JPEG has no transparency: show it as white, not black, so a dark logo stays visible.
                image = image.convert("RGBA")
                background = Image.new("RGB", image.size, "white")
                background.paste(image, mask=image.getchannel("A"))
                image = background
            elif image.mode not in ("RGB", "L"):
                image = image.convert("RGB")
            out = io.BytesIO()
            image.save(out, format="JPEG", quality=85)
    except Exception:  # noqa: BLE001 - an image the model can't be shown is still usable
        return None
    return "image/jpeg", base64.b64encode(out.getvalue()).decode("ascii")


# --- "upload:7" in tool arguments ----------------------------------------------------------------


def upload_id(value):
    match = UPLOAD_REF.match(value.strip()) if isinstance(value, str) else None
    return int(match.group(1)) if match else None


def get_upload(context, upload_pk, kind=None):
    upload = AgentUpload.objects.filter(pk=upload_pk, user=context.user).first()
    if upload is None:
        msg = f"There is no upload:{upload_pk} from this user."
        raise ToolError(msg)
    if kind and upload.kind != kind:
        msg = f"upload:{upload_pk} is a {upload.kind}, not a {kind}."
        raise ToolError(msg)
    return upload


def resolve(context, upload_pk, model):
    """The image or document ``upload:N`` stands for.

    When a card is applied it is the object an earlier action of the same card
    made. While preparing or previewing (inside a transaction that is rolled
    back) it is a stand-in that uses the uploaded file.
    """
    kind = "document" if model._meta.model_name == "document" or "document" in model._meta.label_lower else "image"  # noqa: SLF001
    upload = get_upload(context, upload_pk, kind)
    key = f"upload:{upload.pk}"
    if key in context.batch:
        return context.batch[key]
    if upload.object_id:
        found = model._default_manager.filter(pk=upload.object_id).first()  # noqa: SLF001
        if found is not None:
            from ..tools.read import _media_policy  # noqa: PLC0415

            # The saved object may have moved since; use it only if the user may still choose it.
            usable = _media_policy(kind).instances_user_has_any_permission_for(context.user, ["choose"])
            if not usable.filter(pk=found.pk).exists():
                msg = f"{key} was saved as {kind} id {found.pk}, which you may no longer use."
                raise ToolError(msg)
            return found
    if context.batch.get(APPLYING):
        msg = f"{key} isn't saved as an {kind} yet: add create_{kind} for it to the same card, before its use."
        raise ToolError(msg)
    return stand_in(upload, model)


def stand_in(upload, model):
    """An unsaved-for-good object made from an upload, for checking and previews (rolled back)."""
    from wagtail.models import Collection  # noqa: PLC0415

    title = _("%(name)s (new, from this chat)") % {"name": upload.name}
    obj = model(title=title, collection=Collection.get_first_root_node())
    obj.file.name = upload.file.name  # the stored upload; no copy is made
    if hasattr(obj, "width"):
        obj.width, obj.height = upload.width or 1, upload.height or 1
    if hasattr(obj, "file_size"):
        obj.file_size = upload.size
    obj.save()
    return obj


def copy_file(upload):
    """The upload's bytes, ready to be saved as a new image or document file."""
    with upload.file.open("rb") as handle:
        return ContentFile(handle.read(), name=upload.name)


def written(context, field_file):
    """Remember a file stored while a card is applied: storage is not rolled back with the database."""
    context.batch.setdefault(WRITTEN, []).append((field_file.storage, field_file.name))


def delete_written(context):
    """Delete the files a rolled-back card stored; nothing points to them any more."""
    for storage, name in context.batch.get(WRITTEN, []):
        try:
            storage.delete(name)
        except Exception:  # noqa: BLE001 - a file left behind is not worth failing for
            logger.warning("wagtail-agent: could not delete %s after a rolled-back card", name)


def upload_collection():
    """The collection uploads go to by default, made under the root when first needed."""
    from wagtail.models import Collection  # noqa: PLC0415

    name = conf.get("UPLOAD_COLLECTION")
    root = Collection.get_first_root_node()
    existing = root.get_children().filter(name=name).first()
    return existing or root.add_child(name=name)
