"""The building blocks of the agent's tools.

A tool is one thing the agent can do in the admin, as the logged-in user:
search pages, read a snippet, (from M2) create a page. Projects add their own
with the ``register_agent_tools`` hook::

    from wagtail import hooks
    from wagtail_agent.tools import Tool

    class CountBookings(Tool):
        name = "count_bookings"
        description = "How many bookings an event has."
        input_schema = {
            "type": "object",
            "properties": {"event_id": {"type": "integer"}},
            "required": ["event_id"],
            "additionalProperties": False,
        }

        def is_available(self, context):
            return context.user.has_perm("events.view_booking")

        def run(self, context, event_id):
            return {"bookings": Booking.objects.filter(event_id=event_id).count()}

    @hooks.register("register_agent_tools")
    def register_tools():
        return [CountBookings()]
"""

from dataclasses import dataclass
from dataclasses import field

from django.utils.translation import gettext as _


def found(count):
    """The usual summary of a search: how many results."""
    return _("Found: %(count)s") % {"count": count}


CHANGED = "__changed__"


class ToolError(Exception):
    """A tool could not do what was asked; the message goes back to the model."""


@dataclass
class AgentContext:
    """Who the agent is acting for, and where."""

    user: object
    request: object = None
    conversation: object = None
    site: object = None
    # While a card is applied: objects its earlier actions made, e.g. {"upload:7": <Image>}.
    batch: dict = field(default_factory=dict)

    def mark_changed(self, obj):
        """While a card is applied: one of its actions changed ``obj``."""
        self.batch.setdefault(CHANGED, set()).add((obj._meta.label_lower, obj.pk))  # noqa: SLF001

    def changed_by_card(self, obj):
        """An earlier action of the card being applied changed ``obj``.

        Its newer revision is then the card's own, not a change by someone else.
        """
        return (obj._meta.label_lower, obj.pk) in self.batch.get(CHANGED, ())  # noqa: SLF001


class Tool:
    name = ""
    # Shown to the user in the chat while the tool runs; defaults to the name.
    label = ""
    description = ""
    # "read" tools run straight away; "write" tools only propose a change (see WriteTool).
    kind = "read"
    # True: the turn ends after this tool, e.g. a question to the user.
    ends_turn = False
    input_schema = {"type": "object", "properties": {}, "additionalProperties": False}

    def get_input_schema(self, context):
        """The JSON schema of the arguments; override to build it per user or site."""
        return self.input_schema

    def get_description(self, context):
        return self.description

    def is_available(self, context):
        """Offer the tool to the model at all? Check the user's permissions here."""
        return True

    def run(self, context, **arguments):
        """Do the work and return something JSON can serialise; raise ToolError on failure."""
        raise NotImplementedError

    def summarize(self, result):
        """A short line for the chat and the activity report."""
        if isinstance(result, dict):
            for key in ("results", "pages", "items", "users", "groups", "collections", "models"):
                if isinstance(result.get(key), list):
                    return found(len(result[key]))
        return ""

    def spec(self, context):
        return {
            "name": self.name,
            "description": self.get_description(context),
            "input_schema": self.get_input_schema(context),
        }


@dataclass
class Prepared:
    """A checked change, ready to show on a card. Nothing has been written yet.

    ``rows`` are what the card lists: ``{"label", "value", "assumed"}``. ``state``
    is JSON that ``apply`` gets back, e.g. the revision the change was based on.
    """

    title: str
    rows: list = field(default_factory=list)
    warnings: list = field(default_factory=list)
    state: dict = field(default_factory=dict)
    preview: bool = False
    # A thumbnail shown on the card (e.g. an image about to be added).
    image_url: str = ""
    # Can't be undone (a delete): the card is red and the user types ``confirm_count``
    # (the number of items removed) before Confirm works.
    danger: bool = False
    confirm_count: int = 0
    # What a delete removes, as "app.model:pk" keys, so one card can't delete the same item twice.
    deletes: list = field(default_factory=list)
    # How many machine translations confirming runs; one card runs at most ``translate.MAX_TRANSLATIONS``.
    translations: int = 0


class WriteTool(Tool):
    """A tool that changes something. It never writes when the model calls it.

    ``prepare`` checks the arguments and the user's permissions and describes
    the change; the user sees it on a card. Only when they confirm does
    ``apply`` run, in a transaction, after checking everything again.
    """

    kind = "write"

    def prepare(self, context, **arguments):
        """Return a Prepared; raise ToolError when the change can't be made."""
        raise NotImplementedError

    def apply(self, context, arguments, state):
        """Make the change. Return ``{"summary", "object_id"?, "edit_url"?}``; raise ToolError on failure."""
        raise NotImplementedError

    def preview_object(self, context, arguments):
        """An unsaved object showing the change, for the card's preview; None if there is none."""
        return None

    def run(self, context, **arguments):
        msg = "Write tools are prepared and applied, not run."
        raise ToolError(msg)
