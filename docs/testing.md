# Testing with the scripted provider

The `scripted` provider replays fixed model turns, so tests make no API calls:

```python
# settings used by your tests
WAGTAIL_AGENT = {"PROVIDER": "scripted"}
```

```python
from wagtail_agent.agent import proposals, run_turn
from wagtail_agent.providers import scripted
from wagtail_agent.tools import AgentContext


def test_cancel_booking(admin_user, booking, conversation):
    scripted.SCRIPT[:] = [
        {"tool_calls": [{"name": "cancel_booking", "arguments": {"booking_id": booking.pk}}]},
        {"text": "Here is the card."},
    ]
    context = AgentContext(user=admin_user, conversation=conversation)
    events = list(run_turn(context, "Cancel Sara's booking"))

    card = conversation.proposals.get()
    assert card.is_pending  # nothing changed yet
    proposals.apply(context, card.pk)
    booking.refresh_from_db()
    assert booking.cancelled
```

- **Turns:** each model call takes the next turn from `scripted.SCRIPT`. A
  turn is `{"text", "tool_calls", "stop_reason", "error"}`.
- **What the model was sent:** every call is recorded in `scripted.CALLS`
  (system prompt, messages and tools), so you can check what the model saw.

To try the chat by hand without an API key, see `dev/README.md`
(`DEMO_SCRIPTED=1`).
