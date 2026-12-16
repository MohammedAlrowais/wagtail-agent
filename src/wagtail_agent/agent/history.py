"""A conversation's stored messages, as the provider-neutral list the clients take."""

from .. import conf
from ..models import Message

SUMMARY_PROMPT = """\
Summarise this conversation between a website editor and the AI assistant of their \
Wagtail admin, so the assistant can carry on without it. Keep every fact that may \
matter later: what the user asked for and decided, ids and titles of pages and other \
items, open questions. Write plain text, at most 300 words, in the language the user writes in.

{previous}The conversation:
{transcript}"""


def neutral(message):
    if message.role == Message.Role.USER:
        return with_attachments({"role": "user", "content": message.content}, message)
    if message.role == Message.Role.EVENT:
        return {"role": "user", "content": f"[Event, not written by the user] {message.content}"}
    if message.role == Message.Role.TOOL:
        return {
            "role": "tool",
            "tool_call_id": message.tool_call_id,
            "name": message.tool_name,
            "content": message.content,
            "is_error": message.is_error,
        }
    return {
        "role": "assistant",
        "content": message.content,
        "tool_calls": message.tool_calls or [],
        "raw": message.raw,
        "provider": message.provider,
        "model": message.model,
    }


def with_attachments(entry, message):
    """Name the files attached to a user message, and show its images to the model."""
    if not message.attachments:
        return entry
    from ..models import AgentUpload  # noqa: PLC0415
    from .uploads import model_image  # noqa: PLC0415

    found = AgentUpload.objects.filter(pk__in=[a.get("upload_id") for a in message.attachments])
    if not found:
        return entry
    entry["content"] += "\n\n[Files attached: " + "; ".join(u.describe() for u in found) + "]"
    images = [model_image(u) for u in found]
    images = [{"media_type": m, "data": d} for m, d in (i for i in images if i)]
    if images:
        entry["images"] = images
    return entry


def build_history(conversation):
    """The messages since the last summary, repaired so every tool call has a result."""
    messages = list(conversation.messages.filter(id__gt=conversation.summarized_upto))
    out = []
    if conversation.summary:
        out.append({"role": "user", "content": f"(Summary of our earlier conversation)\n{conversation.summary}"})
    for position, message in enumerate(messages):
        if message.role == Message.Role.ASSISTANT and not message.content and not message.tool_calls:
            continue  # an error only: nothing the model said
        out.append(neutral(message))
        if message.role == Message.Role.ASSISTANT:
            # Only the results saved after this message answer it: ids can repeat between turns.
            answered = set()
            for later in messages[position + 1 :]:
                if later.role == Message.Role.ASSISTANT:
                    break
                if later.role == Message.Role.TOOL:
                    answered.add(later.tool_call_id)
            # A turn stopped before its tools ran (the page was closed): answer them as failed.
            out.extend(
                {
                    "role": "tool",
                    "tool_call_id": call["id"],
                    "name": call["name"],
                    "content": "Not run: the request was stopped.",
                    "is_error": True,
                }
                for call in message.tool_calls or []
                if call["id"] not in answered
            )
    return out


def _size(message):
    return len(message.content) + len(str(message.tool_calls or ""))


def maybe_summarize(conversation, client):
    """Summarise older turns once the conversation is long. Returns True if it did."""
    limit = int(conf.get("SUMMARIZE_AFTER_CHARS") or 0)
    messages = list(conversation.messages.filter(id__gt=conversation.summarized_upto))
    if not limit or sum(_size(m) for m in messages) <= limit:
        return False
    # Keep roughly the last third, starting at a user message.
    keep_from, kept = None, 0
    for message in reversed(messages):
        kept += _size(message)
        if message.role == Message.Role.USER and kept >= limit // 3:
            keep_from = message
            break
    if keep_from is None or keep_from == messages[0]:
        return False
    old = [m for m in messages if m.id < keep_from.id]
    transcript = "\n".join(_line(m) for m in old)
    previous = f"An earlier summary:\n{conversation.summary}\n\n" if conversation.summary else ""
    result = client.complete(
        "You write short, faithful summaries.", SUMMARY_PROMPT.format(previous=previous, transcript=transcript)
    )
    if result is None or not result.text.strip():
        return False
    conversation.summary = result.text.strip()
    conversation.summarized_upto = old[-1].id
    conversation.save(update_fields=["summary", "summarized_upto", "updated_at"])
    return result


def _line(message):
    if message.role == Message.Role.TOOL:
        return f"[tool {message.tool_name} result] {message.content[:1500]}"
    calls = ", ".join(c["name"] for c in message.tool_calls or [])
    suffix = f" [called: {calls}]" if calls else ""
    return f"{message.role}: {message.content[:4000]}{suffix}"
