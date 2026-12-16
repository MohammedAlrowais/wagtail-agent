"""A fake model that replays fixed turns: for tests and demos, no API calls.

Queue turns before a conversation runs::

    from wagtail_agent.providers import scripted
    scripted.SCRIPT[:] = [
        {"tool_calls": [{"name": "search_pages", "arguments": {"query": "news"}}]},
        {"text": "There are 3 news pages."},
    ]

Each model call takes the next turn. When the queue is empty the model
answers with ``DEFAULT_REPLY``. Every call is recorded in ``CALLS``.
"""

import itertools

from .base import BaseClient
from .base import TurnResult

SCRIPT = []
CALLS = []
DEFAULT_REPLY = "(scripted model: no more turns queued)"
_ids = itertools.count(1)


class ScriptedClient(BaseClient):
    def stream(self, system, messages, tools):
        CALLS.append({"system": system, "messages": [dict(m) for m in messages], "tools": tools})
        turn = SCRIPT.pop(0) if SCRIPT else {"text": DEFAULT_REPLY}
        if turn.get("error"):
            from .base import ProviderError  # noqa: PLC0415

            raise ProviderError(turn["error"])
        text = turn.get("text", "")
        for word in text.split(" ") if text else []:
            yield {"type": "text", "text": word + " "}
        calls = [
            {"id": call.get("id") or f"call_{next(_ids)}", "name": call["name"], "arguments": call.get("arguments", {})}
            for call in turn.get("tool_calls", [])
        ]
        yield {
            "type": "done",
            "result": TurnResult(
                text=text,
                tool_calls=calls,
                stop_reason=turn.get("stop_reason") or ("tool_use" if calls else "end"),
                input_tokens=turn.get("input_tokens", 100),
                output_tokens=turn.get("output_tokens", 20),
                model="scripted",
            ),
        }
