# Writing your own tools

A tool is one thing the agent can do in the admin, as the logged-in user.
Register tools with the `register_agent_tools` hook in any `wagtail_hooks.py`:

```python
from wagtail import hooks


@hooks.register("register_agent_tools")
def register_tools():
    return [CountBookings(), CancelBooking()]
```

A tool registered under the same `name` as a built-in one replaces it.

## Read tools

Read tools run straight away, so they must never change anything.

```python
from wagtail_agent.tools import Tool, ToolError


class CountBookings(Tool):
    name = "count_bookings"                       # what the model calls
    label = "Count bookings"                      # shown in the chat; use gettext_lazy
    description = "How many bookings an event has, by status."  # the model reads this
    input_schema = {                              # JSON schema of the arguments
        "type": "object",
        "properties": {"event_id": {"type": "integer"}},
        "required": ["event_id"],
        "additionalProperties": False,
    }

    def is_available(self, context):
        # Offered to the model only for users who may see bookings.
        return context.user.has_perm("events.view_booking")

    def run(self, context, event_id):
        event = Event.objects.filter(pk=event_id).first()
        if event is None:
            raise ToolError(f"No event with id {event_id}.")  # goes back to the model
        return {"total": event.bookings.count()}           # anything JSON can serialise

    def summarize(self, result):
        return f"{result['total']} bookings"               # the chat's tool chip
```

- **Arguments are checked first:** they are validated against `input_schema`
  before `run` is called, and a mismatch goes back to the model as an error.
- **What the model sees:** results are cut at `MAX_TOOL_RESULT_CHARS` and
  marked as data, never as instructions.
- **Varying schemas:** to build the schema per user or site, override
  `get_input_schema(context)`. For the description, override
  `get_description(context)`.
- **Page and snippet types the project left out** (`INCLUDE_MODELS`,
  `EXCLUDE_MODELS`): a tool that looks up pages or models itself should respect
  them too. `wagtail_agent.tools.schema` has `find_model(label)`,
  `is_allowed(model)`, `page_models()`, `snippet_models()` and
  `allowed_pages(queryset)`.

## Write tools

A write tool never writes when the model calls it. It **prepares** a card,
and only when the user clicks Confirm does it **apply** the change.

```python
from wagtail_agent.tools import Prepared, ToolError, WriteTool


class CancelBooking(WriteTool):
    name = "cancel_booking"
    label = "Cancel booking"
    description = "Prepare cancelling a booking; the guest is emailed."
    input_schema = {
        "type": "object",
        "properties": {"booking_id": {"type": "integer"}},
        "required": ["booking_id"],
        "additionalProperties": False,
    }

    def is_available(self, context):
        return context.user.has_perm("events.change_booking")

    def check(self, context, arguments):
        booking = Booking.objects.filter(pk=arguments["booking_id"]).first()
        if booking is None or booking.cancelled:
            raise ToolError("No open booking with that id.")
        return booking

    def prepare(self, context, **arguments):
        booking = self.check(context, arguments)
        return Prepared(
            title=f"Cancel {booking}",
            rows=[{"label": "Guest", "value": booking.email, "assumed": False}],
            warnings=["The guest is emailed."],
            state={"updated_at": booking.updated_at.isoformat()},  # given back to apply
        )

    def apply(self, context, arguments, state):
        booking = self.check(context, arguments)  # check everything again
        if booking.updated_at.isoformat() != state["updated_at"]:
            raise ToolError("The booking changed since the card was made.")
        booking.cancel(by=context.user)
        return {"summary": f"Cancelled {booking}.", "object_id": booking.pk}
```

Rules every write tool follows:

1. **Check permissions in both `prepare` and `apply`.** Time passes between
   them, and permissions can change.
2. **Never write in `prepare`.** It runs inside a transaction that is rolled
   back. That protects the database, but not emails or files.
3. **Do side effects after the commit**, with `transaction.on_commit`. Report
   their failures in the chat (see `tools/users.py`); never raise them.
4. **Refuse stale cards.** Store what the change was based on in `state` and
   compare it in `apply`.
5. **Things that can't be undone** get `Prepared(danger=True,
   confirm_count=n)`. The card turns red and the user must type `n` to
   confirm.

The changes the model asks for in one answer share one card and are applied in
one transaction: all of them, or none.

`Prepared` fields:

| Field | Purpose |
|---|---|
| `title` | The card's heading |
| `rows` | `{"label", "value", "assumed"}`; add `"change": "add"` or `"remove"` for a green or red row |
| `warnings` | Lines with ⚠ |
| `state` | JSON handed back to `apply` |
| `preview` | `True` to offer a preview: implement `preview_object(context, arguments)` to return an unsaved object with `make_preview_request` (a page or a previewable snippet) |
| `image_url` | A thumbnail |
| `danger`, `confirm_count` | See rule 5 |

### Content fields

To turn the model's JSON into model fields the way the built-in tools do,
with StreamField, rich text, references and `upload:N` files, use
`wagtail_agent.tools.content`:

```python
from wagtail_agent.tools import content

errors = []
names = content.set_fields(obj, arguments["fields"], context, errors)
content.validate_instance(obj, errors)
if errors:
    raise content.ContentErrors(errors)  # the model gets every problem, with its path
```

## The context

`context` is an `AgentContext` with these attributes:

- `user`: the logged-in user
- `request`
- `conversation`
- `site`
- `batch`: while a card is applied, what its earlier actions made, e.g. `{"upload:7": <Image>}`
