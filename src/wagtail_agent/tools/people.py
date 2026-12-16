"""Names of users, whatever the project's user model looks like.

Some user models have ``first_name`` and ``last_name`` (Django's default), others a
single ``name`` field and no username (e.g. cookiecutter-django: email login).
"""

from django.contrib.auth import get_user_model

from .schema import _has_field

NAME_FIELDS = ("name", "first_name", "last_name")
SEARCH_FIELDS = ("username", "email", "name", "first_name", "last_name")


def has_field(model, name):
    return _has_field(model, name)


def display_name(user):
    """The person's name as the project stores it, or ''."""
    model = type(user)
    if has_field(model, "name"):
        return (user.name or "").strip()
    if has_field(model, "first_name"):
        last = user.last_name if has_field(model, "last_name") else ""
        return f"{user.first_name or ''} {last or ''}".strip()
    return ""


def set_name(user, full_name):
    """Store ``full_name`` in a ``name`` field, or split it over first and last name."""
    model = type(user)
    full_name = (full_name or "").strip()
    if has_field(model, "name"):
        user.name = full_name
    elif has_field(model, "first_name"):
        first, _space, last = full_name.partition(" ")
        user.first_name = first
        if has_field(model, "last_name"):
            user.last_name = last


def search_fields():
    model = get_user_model()
    return [name for name in SEARCH_FIELDS if has_field(model, name)]
