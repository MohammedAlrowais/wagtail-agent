"""Tools for admin users. No password is ever set, shown or stored by the agent.

New users get an unusable password and an email with a link to choose their
own, the same link the admin's "Forgotten password?" sends.
"""

import logging
import re

import django
from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.auth.forms import PasswordResetForm
from django.contrib.auth.models import Group
from django.core.exceptions import ValidationError
from django.core.validators import validate_email
from django.db import transaction
from django.utils.translation import gettext as _
from django.utils.translation import gettext_lazy
from django.utils.translation import ngettext
from wagtail.admin.admin_url_finder import AdminURLFinder
from wagtail.log_actions import log
from wagtail.permission_policies import ModelPermissionPolicy

from .. import conf
from .base import Prepared
from .base import ToolError
from .base import WriteTool
from .groups import check_can_grant
from .groups import group_grants
from .people import display_name
from .people import has_field
from .people import set_name

logger = logging.getLogger(__name__)

USER_FIELDS = ("name", "first_name", "last_name", "email", "is_active", "is_superuser")
SENDS_NO_MAIL = ("console", "locmem", "dummy", "filebased")


def user_policy():
    return ModelPermissionPolicy(get_user_model())


def password_reset_enabled():
    management = getattr(settings, "WAGTAIL_PASSWORD_MANAGEMENT_ENABLED", True)
    return getattr(settings, "WAGTAIL_PASSWORD_RESET_ENABLED", management)


def mail_warning():
    if django.VERSION >= (6, 1):  # MAILERS replaces EMAIL_BACKEND
        backend = ((getattr(settings, "MAILERS", None) or {}).get("default") or {}).get("BACKEND", "")
    else:
        backend = getattr(settings, "EMAIL_BACKEND", "")
    if any(f".{name}." in backend for name in SENDS_NO_MAIL):
        return _("This site's email backend (%(backend)s) doesn't really send email.") % {
            "backend": backend.rsplit(".", 2)[-2]
        }
    return ""


def _groups(context, names, path):
    groups = []
    for name in names or []:
        group = Group.objects.filter(name__iexact=name).first() if isinstance(name, str) else None
        group = group or (Group.objects.filter(pk=name).first() if isinstance(name, int) else None)
        if group is None:
            msg = f"{path}: no group {name!r}; see list_groups."
            raise ToolError(msg)
        if not context.user.is_superuser:
            check_can_grant(context.user, group_grants(group), f"add people to “{group.name}”, a group")
        groups.append(group)
    return groups


class _Invite(PasswordResetForm):
    def __init__(self, user):
        super().__init__({"email": user.email})
        self.invitee = user

    def get_users(self, email):
        return [self.invitee]


def send_invitation(request, user, inviter, conversation=None):
    """Email ``user`` a link to choose a password. A failure is told in the chat, never raised:
    the user already exists by then."""
    try:
        _send(request, user, inviter)
    except Exception as exc:  # noqa: BLE001 - SMTP and backend errors of any kind
        logger.warning("wagtail-agent: invitation to %s failed", user.email, exc_info=True)
        if conversation is not None:
            from ..models import Message  # noqa: PLC0415

            Message.objects.create(
                conversation=conversation,
                role=Message.Role.EVENT,
                content=f"The invitation email to {user.email} could not be sent ({type(exc).__name__}). "
                "The account exists; they can use “Forgotten password?” once email works.",
                summary=_("The invitation to %(email)s could not be sent: %(error)s")
                % {"email": user.email, "error": exc},
            )


def _send(request, user, inviter):
    form = _Invite(user)
    if not form.is_valid():
        return
    site_name = getattr(settings, "WAGTAIL_SITE_NAME", "") or (request.get_host() if request else "")
    form.save(
        request=request,
        use_https=bool(request and request.is_secure()),
        domain_override=None if request else site_name,
        subject_template_name="wagtail_agent/emails/invitation_subject.txt",
        email_template_name="wagtail_agent/emails/invitation.txt",
        extra_email_context={
            "site_name": site_name,
            "inviter_name": display_name(inviter) or inviter.get_username(),
        },
    )


def _username_from(email, taken):
    base = re.sub(r"[^\w.@+-]", "", email.split("@")[0].lower())[:140] or "user"
    name, number = base, 2
    while name in taken:
        name = f"{base}{number}"
        number += 1
    return name


class CreateUsers(WriteTool):
    name = "create_users"
    label = gettext_lazy("Create users")
    description = (
        "Prepare new admin users (up to 20 per card) with their groups. Nobody sets a password: each new "
        "user is emailed a link to choose one. Only superusers may create superusers."
    )
    input_schema = {
        "type": "object",
        "properties": {
            "users": {
                "type": "array",
                "minItems": 1,
                "items": {
                    "type": "object",
                    "properties": {
                        "email": {"type": "string"},
                        "name": {"type": "string", "description": "Full name."},
                        "first_name": {"type": "string"},
                        "last_name": {"type": "string"},
                        "username": {"type": "string", "description": "Leave out to make one from the email."},
                        "groups": {"type": "array", "items": {"type": "string"}, "description": "Group names."},
                        "is_superuser": {"type": "boolean"},
                    },
                    "required": ["email"],
                    "additionalProperties": False,
                },
            },
            "send_invitations": {
                "type": "boolean",
                "description": "Email each user a link to set a password (default true).",
            },
        },
        "required": ["users"],
        "additionalProperties": False,
    }

    def is_available(self, context):
        return user_policy().user_has_permission(context.user, "add")

    def build(self, context, arguments):
        user_model = get_user_model()
        items = arguments["users"]
        if len(items) > int(conf.get("MAX_USERS_PER_CARD")):
            msg = f"At most {conf.get('MAX_USERS_PER_CARD')} users per card."
            raise ToolError(msg)
        username_field = user_model.USERNAME_FIELD
        taken = set(user_model.objects.values_list(username_field, flat=True))
        emails = {e.lower() for e in user_model.objects.exclude(email="").values_list("email", flat=True)}
        built, errors = [], []
        for i, item in enumerate(items):
            path = f"users[{i}]"
            email = (item.get("email") or "").strip()
            try:
                validate_email(email)
            except ValidationError:
                errors.append(f"{path}.email: {email!r} is not a valid email address")
                continue
            if email.lower() in emails:
                errors.append(f"{path}.email: a user with {email} already exists")
                continue
            emails.add(email.lower())
            if username_field == "email":
                username = email
            else:
                username = (item.get("username") or "").strip() or _username_from(email, taken)
                if username in taken:
                    errors.append(f"{path}.username: {username!r} is taken")
                    continue
            taken.add(username)
            if item.get("is_superuser") and not context.user.is_superuser:
                errors.append(f"{path}.is_superuser: only superusers can create superusers")
                continue
            user = user_model(**{username_field: username})
            user.email = email
            if item.get("name"):
                set_name(user, item["name"])
            for name in ("first_name", "last_name"):
                if item.get(name) is not None and has_field(user_model, name):
                    setattr(user, name, item[name].strip())
            user.is_superuser = bool(item.get("is_superuser"))
            user.set_unusable_password()
            try:
                user.full_clean(exclude=["password"])
            except ValidationError as exc:
                errors.extend(f"{path}.{k}: {m}" for k, ms in exc.message_dict.items() for m in ms)
                continue
            try:
                groups = _groups(context, item.get("groups"), f"{path}.groups")
            except ToolError as exc:
                errors.append(str(exc))
                continue
            built.append((user, groups))
        if errors:
            raise ToolError("The users have problems:\n- " + "\n- ".join(errors))
        invite = arguments.get("send_invitations", True) and password_reset_enabled()
        return built, invite

    def prepare(self, context, **arguments):
        built, invite = self.build(context, arguments)
        rows = [
            {
                "label": user.get_username(),
                "value": " · ".join(
                    filter(
                        None,
                        [
                            display_name(user),
                            user.email,
                            ", ".join(g.name for g in groups) or _("no groups"),
                            _("superuser") if user.is_superuser else "",
                        ],
                    )
                ),
                "assumed": False,
            }
            for user, groups in built
        ]
        warnings = []
        if arguments.get("send_invitations", True) and not password_reset_enabled():
            warnings.append(
                _(
                    "Password reset is turned off on this site, so no invitation is sent: "
                    "an administrator must set passwords."
                )
            )
        elif invite:
            rows.append(
                {"label": _("Then"), "value": _("Email each one a link to choose a password"), "assumed": False}
            )
            if mail_warning():
                warnings.append(mail_warning())
        count = len(built)
        title = ngettext("Create %(count)s user", "Create %(count)s users", count) % {"count": count}
        if count == 1:
            title = _("Create user")
        return Prepared(title=title, rows=rows, warnings=warnings)

    def apply(self, context, arguments, state):
        built, invite = self.build(context, arguments)
        request, inviter = context.request, context.user
        for user, groups in built:
            user.save()
            user.groups.set(groups)
            log(instance=user, action="wagtail.create", user=inviter)
            if invite:
                transaction.on_commit(lambda u=user: send_invitation(request, u, inviter, context.conversation))
        names = ", ".join(u.get_username() for u, _g in built)
        summary = _("Created %(names)s.") % {"names": names}
        if invite:
            summary += " " + _("Invitations are emailed.")
        first = built[0][0]
        return {"summary": summary, "object_id": first.pk, "edit_url": AdminURLFinder(inviter).get_edit_url(first)}


class EditUser(WriteTool):
    name = "edit_user"
    label = gettext_lazy("Edit user")
    description = (
        "Prepare changes to a user: name, email, active, superuser (superusers only), and groups to add or "
        "remove. Passwords can't be changed here: users reset their own."
    )
    input_schema = {
        "type": "object",
        "properties": {
            "user_id": {"type": "integer"},
            "fields": {
                "type": "object",
                "properties": {
                    "name": {"type": "string", "description": "Full name."},
                    "first_name": {"type": "string"},
                    "last_name": {"type": "string"},
                    "email": {"type": "string"},
                    "is_active": {"type": "boolean"},
                    "is_superuser": {"type": "boolean"},
                },
                "additionalProperties": False,
            },
            "add_groups": {"type": "array", "items": {"type": "string"}},
            "remove_groups": {"type": "array", "items": {"type": "string"}},
        },
        "required": ["user_id"],
        "additionalProperties": False,
    }

    def is_available(self, context):
        return user_policy().user_has_permission(context.user, "change")

    def build(self, context, arguments):
        user_model = get_user_model()
        target = user_model.objects.filter(pk=arguments["user_id"]).first()
        if target is None:
            msg = f"No user with id {arguments['user_id']}."
            raise ToolError(msg)
        actor = context.user
        if target.is_superuser and not actor.is_superuser:
            msg = "Only superusers can change a superuser."
            raise ToolError(msg)
        fields = arguments.get("fields") or {}
        changes = []
        for name, value in fields.items():
            if name not in USER_FIELDS:
                continue
            if name == "name" and not has_field(user_model, "name"):
                old = display_name(target)
                set_name(target, value)
                changes.append(("name", old, value))
                continue
            if not has_field(user_model, name):
                continue
            if name == "is_superuser" and not actor.is_superuser:
                msg = "Only superusers can make or unmake superusers."
                raise ToolError(msg)
            if target.pk == actor.pk and name in ("is_active", "is_superuser") and value is False:
                msg = "You can't deactivate yourself or remove your own superuser status."
                raise ToolError(msg)
            if name == "email":
                try:
                    validate_email(value)
                except ValidationError as exc:
                    raise ToolError(f"{value!r} is not a valid email address.") from exc
                if user_model.objects.filter(email__iexact=value).exclude(pk=target.pk).exists():
                    msg = f"A user with {value} already exists."
                    raise ToolError(msg)
            changes.append((name, getattr(target, name), value))
            setattr(target, name, value)
        add = _groups(context, arguments.get("add_groups"), "add_groups")
        remove = []
        for name in arguments.get("remove_groups") or []:
            group = Group.objects.filter(name__iexact=name).first()
            if group is None:
                msg = f"remove_groups: no group {name!r}."
                raise ToolError(msg)
            remove.append(group)
        if remove and target.pk == actor.pk and not actor.is_superuser:
            msg = "You can't remove yourself from groups; ask another administrator."
            raise ToolError(msg)
        current = set(target.groups.values_list("pk", flat=True))
        add = [g for g in add if g.pk not in current]
        remove = [g for g in remove if g.pk in current]
        if not changes and not add and not remove:
            msg = "Nothing to change."
            raise ToolError(msg)
        try:
            target.full_clean(exclude=["password"])
        except ValidationError as exc:
            raise ToolError("; ".join(f"{k}: {m}" for k, ms in exc.message_dict.items() for m in ms)) from exc
        return target, changes, add, remove

    def prepare(self, context, **arguments):
        target, changes, add, remove = self.build(context, arguments)
        rows = [{"label": _("User"), "value": target.get_username(), "assumed": False}]
        rows += [{"label": name, "value": f"{old} → {new}", "assumed": False} for name, old, new in changes]
        rows += [
            {"label": "+", "value": _("Group “%(name)s”") % {"name": g.name}, "assumed": False, "change": "add"}
            for g in add
        ]
        rows += [
            {"label": "−", "value": _("Group “%(name)s”") % {"name": g.name}, "assumed": False, "change": "remove"}
            for g in remove
        ]
        return Prepared(title=_("Change user “%(name)s”") % {"name": target.get_username()}, rows=rows)

    def apply(self, context, arguments, state):
        target, _changes, add, remove = self.build(context, arguments)
        target.save()
        target.groups.add(*add)
        target.groups.remove(*remove)
        log(instance=target, action="wagtail.edit", user=context.user)
        return {
            "summary": _("Changed “%(name)s”.") % {"name": target.get_username()},
            "object_id": target.pk,
            "edit_url": AdminURLFinder(context.user).get_edit_url(target),
        }


USER_TOOLS = [CreateUsers, EditUser]
