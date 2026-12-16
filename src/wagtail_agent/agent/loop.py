"""One turn of the agent: the user's message, model calls and tool calls, until it answers.

``run_turn`` is a generator of events the chat page shows as they happen:

    {"type": "text", "text": "..."}                       the model is writing
    {"type": "tool", "id", "name", "label", "status": "running" | "done" | "error", "summary"}
    {"type": "card", "id", "html"}                        a change waiting for confirmation
    {"type": "choices", "question", "options"}            the agent asks; buttons answer
    {"type": "preview", "url", "open_url", "title"}       a page shown in the chat
    {"type": "usage", "input_tokens", "output_tokens", "cached_tokens", "today", "budget"}
    {"type": "error", "message": "..."}
    {"type": "done"}

Everything is saved as it happens, so a turn stopped half way (the page was
closed) keeps what was done, and the next turn carries on from it.
"""

import json
import logging

from django.db import transaction
from django.db.models import Sum
from django.utils import timezone
from django.utils.translation import gettext as _

from .. import conf
from ..models import AuditEntry
from ..models import Message
from ..models import UsageRecord
from ..providers import NotConfigured
from ..providers import ProviderError
from ..providers import get_client
from ..tools import ToolError
from ..tools import available_tools
from ..tools.validate import validate
from . import proposals
from .history import build_history
from .history import maybe_summarize
from .prompt import build_system_prompt

logger = logging.getLogger(__name__)

# Model calls allowed after the tool-call limit is reached, to let the model answer.
ROUNDS_AFTER_LIMIT = 1


def tokens_today(user):
    """Tokens ``user`` used today, cached input tokens counted at CACHED_TOKEN_WEIGHT."""
    start = timezone.localtime().replace(hour=0, minute=0, second=0, microsecond=0)
    totals = UsageRecord.objects.filter(user=user, created_at__gte=start).aggregate(
        i=Sum("input_tokens"), o=Sum("output_tokens"), c=Sum("cached_tokens")
    )
    cached = totals["c"] or 0
    return round((totals["i"] or 0) - cached + cached * conf.CACHED_TOKEN_WEIGHT + (totals["o"] or 0))


def over_budget(user):
    budget = conf.daily_budget()
    return bool(budget) and tokens_today(user) >= budget


def tool_label(tool, name):
    return str(getattr(tool, "label", "") or name.replace("_", " ").capitalize())


def run_turn(context, text=None, attachments=()):  # noqa: C901, PLR0912, PLR0915 - the loop reads best in one piece
    """Answer ``text`` (with uploads); with no text, carry on after an event (e.g. a confirmed card)."""
    conversation = context.conversation
    user = context.user
    if text is not None:
        text = text.strip()
        waiting = proposals.describe_pending(conversation)
        if waiting:
            # Told as an event, not in the instructions, so the conversation only ever grows.
            Message.objects.create(
                conversation=conversation, role=Message.Role.EVENT, content=waiting, raw={"hidden": True}
            )
        Message.objects.create(
            conversation=conversation,
            role=Message.Role.USER,
            content=text,
            attachments=[{"upload_id": u.pk, "kind": u.kind, "name": u.name} for u in attachments],
        )
        for upload in attachments:
            if upload.conversation_id != conversation.pk:
                upload.conversation = conversation
                upload.save(update_fields=["conversation"])
        if not conversation.title:
            conversation.title = text.splitlines()[0][:80]
        conversation.save()
    else:
        last_user = conversation.messages.filter(role=Message.Role.USER).last()
        text = last_user.content if last_user else ""

    def fail(message, content=""):
        Message.objects.create(conversation=conversation, role=Message.Role.ASSISTANT, content=content, error=message)
        return {"type": "error", "message": message}

    if over_budget(user):
        yield fail(_("You have used today's AI budget. It resets at midnight."))
        yield {"type": "done"}
        return
    try:
        client = get_client()
    except NotConfigured as exc:
        yield fail(str(exc))
        yield {"type": "done"}
        return

    tools = available_tools(context)
    specs = [tool.spec(context) for tool in tools.values()]
    max_calls = int(conf.get("MAX_TOOL_CALLS"))
    calls_used = 0
    rounds_after_limit = 0
    card_made = False

    try:
        summary = maybe_summarize(conversation, client)
        if summary:
            _record_usage(context, client, summary)
    except ProviderError:
        logger.warning("wagtail-agent: summarising conversation %s failed", conversation.pk, exc_info=True)

    while True:
        if over_budget(user):
            yield fail(_("You have used today's AI budget. It resets at midnight."))
            break
        written = []
        result = None
        try:
            system = build_system_prompt(context, tools)
            for event in client.stream(system, build_history(conversation), specs):
                if event["type"] == "text":
                    written.append(event["text"])
                    yield event
                elif event["type"] == "done":
                    result = event["result"]
        except ProviderError as exc:
            if exc.usage and (exc.usage.input_tokens or exc.usage.output_tokens):
                yield _record_usage(context, client, exc.usage)  # the failed request still counts
            yield fail(str(exc), "".join(written))
            break
        except GeneratorExit:
            if written:
                Message.objects.create(
                    conversation=conversation,
                    role=Message.Role.ASSISTANT,
                    content="".join(written),
                    error=_("Stopped before the answer was finished."),
                )
            raise
        except Exception:
            # A bug or a malformed answer rather than a provider error: keep what was written.
            logger.exception("wagtail-agent: the answer failed in conversation %s", conversation.pk)
            yield fail(_("Something went wrong while answering. What was done so far is saved."), "".join(written))
            break
        if result is None:
            yield fail(_("The AI provider ended the answer unexpectedly."), "".join(written))
            break

        stop = result.stop_reason
        truncated = stop == "max_tokens" and result.tool_calls
        assistant = Message.objects.create(
            conversation=conversation,
            role=Message.Role.ASSISTANT,
            content=result.text,
            # A cut-off tool call can't be trusted: keep the text, drop the calls.
            tool_calls=[] if truncated or stop == "refusal" else result.tool_calls,
            raw=None if truncated or stop == "refusal" else result.raw,
            provider=client.config["provider"],
            model=result.model or client.config["model"],
            input_tokens=result.input_tokens,
            output_tokens=result.output_tokens,
        )
        yield _record_usage(context, client, result)

        if stop == "refusal":
            assistant.error = _("The AI model declined to answer this request.")
            assistant.save(update_fields=["error"])
            yield {"type": "error", "message": assistant.error}
            break
        if stop == "max_tokens":
            assistant.error = _("The answer was too long and was cut off. Ask for less at a time.")
            assistant.save(update_fields=["error"])
            yield {"type": "error", "message": assistant.error}
            break
        if stop == "filtered":
            assistant.error = _("The AI provider's content filter blocked the answer.")
            assistant.save(update_fields=["error"])
            yield {"type": "error", "message": assistant.error}
            break
        if not result.tool_calls:
            break

        if calls_used >= max_calls:
            rounds_after_limit += 1
            if rounds_after_limit > ROUNDS_AFTER_LIMIT:
                for call in result.tool_calls:
                    _save_result(conversation, call, _("Not run: the tool-call limit was reached."), error=True)
                yield fail(_("The assistant needed too many steps for one message. Try a narrower request."))
                break

        writes, write_failed, ends_turn = [], False, False
        for call in result.tool_calls:
            tool = tools.get(call["name"])
            label = tool_label(tool, call["name"])
            yield {"type": "tool", "id": call["id"], "name": call["name"], "label": label, "status": "running"}
            if calls_used >= max_calls:
                ok, content, summary = (
                    False,
                    f"Not run: you may call at most {max_calls} tools while answering one message. "
                    "Stop calling tools and answer the user with what you have found.",
                    _("limit reached"),
                )
            elif tool is not None and tool.kind == "write":
                calls_used += 1
                if card_made:
                    ok, content, summary = (
                        False,
                        "Not prepared: a card with changes is already waiting for the user in this answer. "
                        "Put all changes of one request in the same answer.",
                        _("not prepared"),
                    )
                else:
                    ok, prepared, summary = prepare_write(context, tool, call)
                    if ok:
                        writes.append((call, prepared, label))
                        continue  # its result is saved once the card exists
                    content, write_failed = prepared, True
            else:
                calls_used += 1
                ok, content, summary = run_tool(context, tools, call, text)
                if ok and call["name"] == "preview_page":
                    try:
                        data = json.loads(content).get("data") or {}
                    except ValueError:  # cut off at MAX_TOOL_RESULT_CHARS: no preview to show
                        data = {}
                    if data.get("preview_url"):
                        yield {
                            "type": "preview",
                            "url": data.get("embed_url") or data["preview_url"],
                            "open_url": data["preview_url"],
                            "title": data.get("title", ""),
                        }
                if ok and tool is not None and tool.ends_turn:
                    ends_turn = True
                    if call["name"] == "ask_user":
                        yield {
                            "type": "choices",
                            "question": call["arguments"]["question"],
                            "options": call["arguments"]["options"],
                        }
            _save_result(conversation, call, content, error=not ok, summary=summary)
            yield {
                "type": "tool",
                "id": call["id"],
                "name": call["name"],
                "label": label,
                "status": "done" if ok else "error",
                "summary": summary,
            }

        if writes:
            problem = "" if write_failed else proposals.delete_problem([prepared for _call, prepared, _label in writes])
            if write_failed or problem:
                for call, _prepared, label in writes:
                    _save_result(
                        conversation,
                        call,
                        problem
                        or "Not proposed, because another change in this answer failed. Fix it, then send all "
                        "the changes again together.",
                        error=True,
                        summary=_("not prepared"),
                    )
                    yield {"type": "tool", "id": call["id"], "name": call["name"], "label": label, "status": "error"}
            else:
                card = proposals.create(context, assistant, [(call, prepared) for call, prepared, _label in writes])
                card_made = True
                for call, _prepared, label in writes:
                    _save_result(
                        conversation,
                        call,
                        f"Prepared as card #{card.pk} with the other changes of this answer. The user sees the card "
                        "with a preview and confirms or cancels it; nothing is saved until then. In one or two "
                        "sentences, tell them what it does and point out anything assumed. Questions marked "
                        "[confirm: …] appear as boxes on the card for the user to fill in before confirming. "
                        "Don't say it is done.",
                        error=False,
                        summary=_("prepared"),
                    )
                    yield {"type": "tool", "id": call["id"], "name": call["name"], "label": label, "status": "done"}
                yield {"type": "card", "id": card.pk, "html": proposals.render_card(card, context.request)}
        if ends_turn:
            break

    yield {"type": "done"}


def _save_result(conversation, call, content, *, error, summary=""):
    Message.objects.create(
        conversation=conversation,
        role=Message.Role.TOOL,
        tool_call_id=call["id"],
        tool_name=call["name"],
        content=content,
        is_error=error,
        summary=str(summary or "")[:500],
    )


def _record_usage(context, client, result):
    UsageRecord.objects.create(
        user=context.user,
        conversation=context.conversation,
        provider=client.config["provider"],
        model=result.model or client.config["model"],
        input_tokens=result.input_tokens,
        output_tokens=result.output_tokens,
        cached_tokens=result.cached_tokens,
    )
    return {
        "type": "usage",
        "input_tokens": result.input_tokens,
        "output_tokens": result.output_tokens,
        "cached_tokens": result.cached_tokens,
        "today": tokens_today(context.user),
        "budget": conf.daily_budget(),
    }


def run_tool(context, tools, call, prompt):
    """Run one read tool. Returns ``(ok, content for the model, summary for the user)``."""
    name, arguments = call["name"], call["arguments"]
    tool = tools.get(name)
    if tool is None:
        return False, f"There is no tool called {name!r}, or you may not use it.", _("unknown tool")
    errors = validate(tool.get_input_schema(context), arguments)
    if errors:
        return False, "Invalid arguments: " + "; ".join(errors), _("invalid arguments")
    if tool.kind != "read":
        return False, "Changing content is not available in this version.", _("not available")
    try:
        with transaction.atomic():
            data = tool.run(context, **arguments)
        ok, summary = True, tool.summarize(data)
        content = json.dumps({"data": data}, ensure_ascii=False, default=str)
    except ToolError as exc:
        ok, summary, content = False, str(exc), str(exc)
    except Exception as exc:  # noqa: BLE001 - one broken tool must not end the conversation
        logger.exception("wagtail-agent: tool %s failed", name)
        ok, summary = False, _("the tool failed")
        content = f"The tool failed with {type(exc).__name__}. Tell the user; don't retry it with the same arguments."
    limit = int(conf.get("MAX_TOOL_RESULT_CHARS"))
    if len(content) > limit:
        content = content[:limit] + "\n[cut off: the result was too long. Narrow the request to see the rest.]"
    AuditEntry.objects.create(
        user=context.user,
        conversation=context.conversation,
        tool=name,
        kind=tool.kind,
        arguments=arguments,
        ok=ok,
        summary=str(summary)[:1000],
        prompt=prompt[:2000],
    )
    return ok, content, summary


def prepare_write(context, tool, call):
    """Check a write call and describe it. Returns ``(ok, Prepared or error text, summary)``."""
    errors = validate(tool.get_input_schema(context), call["arguments"])
    if errors:
        return False, "Invalid arguments: " + "; ".join(errors), _("invalid arguments")
    try:
        with transaction.atomic():
            prepared = tool.prepare(context, **call["arguments"])
            transaction.set_rollback(True)  # preparing must never write
    except ToolError as exc:
        return False, str(exc), _("needs changes")
    except Exception as exc:  # noqa: BLE001
        logger.exception("wagtail-agent: preparing %s failed", tool.name)
        return False, f"Preparing failed with {type(exc).__name__}. Tell the user.", _("the tool failed")
    return True, prepared, _("prepared")
