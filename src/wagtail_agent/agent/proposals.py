"""Cards: changes the agent prepared, waiting for the user to confirm or cancel them."""

import html
import json
import logging
import re

from django.core.exceptions import PermissionDenied
from django.core.exceptions import ValidationError
from django.core.serializers.json import DjangoJSONEncoder
from django.db import transaction
from django.template.loader import render_to_string
from django.urls import reverse
from django.utils import timezone
from django.utils.translation import gettext as _

from ..models import AuditEntry
from ..models import Message
from ..models import Proposal
from ..tools import ToolError
from ..tools import all_tools
from ..tools.content import CONFIRM_RE
from ..tools.deletes import MAX_DELETE
from ..tools.translate import MAX_TRANSLATIONS
from . import uploads

logger = logging.getLogger(__name__)

MAKES_FILES = ("create_image", "create_document")
# "[confirm: what is missing]", as the agent writes it for a fact it doesn't have.
MARKER = CONFIRM_RE
HTML_TAG = re.compile(r"<[a-zA-Z/]")
MAX_ANSWER = 2000


def pending(conversation):
    return conversation.proposals.filter(status=Proposal.Status.PENDING).last()


def create(context, message, prepared_calls):
    """One card for the write calls of one answer; an older pending card is replaced."""
    conversation = context.conversation
    conversation.proposals.filter(status=Proposal.Status.PENDING).update(
        status=Proposal.Status.SUPERSEDED, decided_at=timezone.now()
    )
    # Files become images and documents first, so later actions can use them.
    prepared_calls = sorted(prepared_calls, key=lambda item: item[0]["name"] not in MAKES_FILES)
    return Proposal.objects.create(
        conversation=conversation,
        message=message,
        actions=[
            {
                "tool": call["name"],
                "arguments": call["arguments"],
                "call_id": call["id"],
                "title": str(prepared.title),
                "rows": [{**row, "label": str(row["label"]), "value": str(row["value"])} for row in prepared.rows],
                "warnings": [str(w) for w in prepared.warnings],
                "state": prepared.state,
                "preview": prepared.preview,
                "image_url": prepared.image_url,
                "danger": prepared.danger,
                "confirm_count": prepared.confirm_count,
            }
            for call, prepared in prepared_calls
        ],
    )


def card_problem(prepared):
    """Why the changes of one answer can't go on one card together (deletes, translations), or ""."""
    seen = set()
    for p in prepared:
        if seen.intersection(p.deletes):
            return (
                "Not proposed: two of these changes delete the same item (a page's child pages are deleted with "
                "it). Send the deletes again without the overlap."
            )
        seen.update(p.deletes)
    total = sum(p.confirm_count for p in prepared if p.danger)
    if total > MAX_DELETE:
        return (
            f"Not proposed: together these changes delete {total} items, and at most {MAX_DELETE} can be deleted "
            "per card. Tell the user, and propose a part of them."
        )
    translations = sum(p.translations for p in prepared)
    if translations > MAX_TRANSLATIONS:
        return (
            f"Not proposed: together these changes make {translations} translations, and at most "
            f"{MAX_TRANSLATIONS} can run per card. Tell the user, and propose a part of them."
        )
    return ""


def apply(context, proposal_id, prompt="", answers=None):
    """Run a card's actions in one transaction. Returns the updated Proposal.

    ``answers`` fill the card's [confirm: …] questions first (see ``fill``). Its ``applied`` is False when
    the card was no longer waiting (e.g. another request confirmed it first).
    """
    tools = all_tools()
    with transaction.atomic():
        proposal = Proposal.objects.select_for_update().get(pk=proposal_id)
        proposal.applied = proposal.is_pending
        if not proposal.applied:
            return proposal
        if answers:
            fill(proposal, answers)
        results, error = [], ""
        context.batch = {uploads.APPLYING: True}
        try:
            with transaction.atomic():
                for action in proposal.actions:
                    tool = tools.get(action["tool"])
                    if tool is None or not tool.is_available(context):
                        raise ToolError(_("You may no longer do this: %(title)s") % {"title": action["title"]})
                    result = tool.apply(context, action["arguments"], action.get("state") or {})
                    # Stored as JSON: ids may be UUIDs, a custom tool may return dates or decimals.
                    results.append(json.loads(json.dumps(result, cls=DjangoJSONEncoder)))
        except ToolError as exc:
            error = str(exc)
        except (ValidationError, PermissionDenied) as exc:
            error = "; ".join(getattr(exc, "messages", [str(exc)]))
        except Exception:
            logger.exception("wagtail-agent: applying proposal %s failed", proposal.pk)
            error = _("Something went wrong while saving. Nothing was changed.")
        if error:
            uploads.delete_written(context)
        context.batch = {}
        proposal.status = Proposal.Status.FAILED if error else Proposal.Status.CONFIRMED
        proposal.result = {"error": error} if error else {"results": results}
        proposal.decided_at = timezone.now()
        proposal.save(update_fields=["status", "result", "decided_at"])

        for index, action in enumerate(proposal.actions):
            ok = not error
            AuditEntry.objects.create(
                user=context.user,
                conversation=context.conversation,
                tool=action["tool"],
                kind=AuditEntry.Kind.WRITE,
                arguments=action["arguments"],
                ok=ok,
                summary=(results[index]["summary"] if ok else error)[:1000],
                prompt=prompt[:2000],
            )
        if error:
            note = f"The user confirmed card #{proposal.pk}, but it failed and nothing was changed: {error}"
            shown = _("You confirmed the change, but it failed.")
        else:
            lines = "; ".join(_describe_result(r) for r in proposal.result["results"])
            note = f"The user confirmed card #{proposal.pk}. Done: {lines}"
            shown = _("You confirmed the change.")
        Message.objects.create(
            conversation=context.conversation,
            role=Message.Role.EVENT,
            content=note,
            summary=shown,
            raw={"proposal": proposal.pk},
        )
    return proposal


def _describe_result(result):
    """One line for the model about an applied action. Not every tool returns an edit URL."""
    details = []
    if result.get("object_id"):
        details.append(f"id {result['object_id']}")
    if result.get("edit_url"):
        details.append(f"edit: {result['edit_url']}")
    return result["summary"] + (f" ({', '.join(details)})" if details else "")


def cancel(context, proposal):
    """Cancel a card that is still waiting. Returns the card as it is now."""
    with transaction.atomic():
        # Read the card again under a lock: a confirm may have applied it meanwhile.
        proposal = Proposal.objects.select_for_update().get(pk=proposal.pk)
        if not proposal.is_pending:
            return proposal
        proposal.status = Proposal.Status.REJECTED
        proposal.decided_at = timezone.now()
        proposal.save(update_fields=["status", "decided_at"])
        Message.objects.create(
            conversation=context.conversation,
            role=Message.Role.EVENT,
            content=f"The user cancelled card #{proposal.pk}. Nothing was changed.",
            summary=_("You cancelled the change."),
            raw={"proposal": proposal.pk},
        )
    return proposal


def typed_count(proposal):
    """The number the user must type to confirm a card that can't be undone; 0 when none is needed."""
    if not any(a.get("danger") for a in proposal.actions):
        return 0
    return sum(int(a.get("confirm_count") or 0) for a in proposal.actions) or 1


def describe_pending(conversation):
    """For the system prompt: the card waiting for confirmation, if any."""
    proposal = pending(conversation)
    if proposal is None:
        return ""
    lines = "\n".join(f"- {a['tool']}({_compact(a['arguments'])})" for a in proposal.actions)
    return (
        f"Card #{proposal.pk} is waiting for the user to confirm or cancel it:\n{lines}\n"
        "If the user asks to change it, call the same tools again with the complete corrected arguments; "
        "the new card replaces this one. Don't say the change is done: only the user's confirmation does that."
    )


def _compact(arguments):
    text = json.dumps(arguments, ensure_ascii=False)
    return text if len(text) < 3000 else text[:3000] + "…"


def questions(proposal):
    """The distinct [confirm: …] markers in a card's arguments: [{"marker", "question"}]."""
    found = {}

    def walk(value):
        if isinstance(value, str):
            for match in MARKER.finditer(value):
                found.setdefault(match.group(0), match.group(1))
        elif isinstance(value, dict):
            for item in value.values():
                walk(item)
        elif isinstance(value, list | tuple):
            for item in value:
                walk(item)

    for action in proposal.actions:
        walk(action["arguments"])
    return [{"marker": marker, "question": question} for marker, question in found.items()]


def fill(proposal, answers):
    """Put the user's answers in place of the card's [confirm: …] markers, before it is applied.

    ``answers`` maps a marker, exactly as ``questions`` gives it, to the text that replaces it.
    Unknown markers and blank answers are ignored; the tools validate the result again on apply.
    """
    known = {q["marker"] for q in questions(proposal)}
    answers = {
        marker: str(text).strip()[:MAX_ANSWER]
        for marker, text in (answers or {}).items()
        if marker in known and str(text).strip()
    }
    if not answers:
        return proposal

    def replace(value):
        if isinstance(value, str):
            # Inside HTML (rich text), the answer is text, not markup.
            escape = html.escape if HTML_TAG.search(value) else str
            return MARKER.sub(lambda m: escape(answers[m.group(0)]) if m.group(0) in answers else m.group(0), value)
        if isinstance(value, dict):
            return {key: replace(item) for key, item in value.items()}
        if isinstance(value, list):
            return [replace(item) for item in value]
        return value

    for action in proposal.actions:
        action["arguments"] = replace(action["arguments"])
        action["rows"] = [{**row, "value": replace(row["value"])} for row in action.get("rows") or []]
    if not questions(proposal):
        # The "points marked [confirm: …]" warning no longer applies.
        for action in proposal.actions:
            action["warnings"] = [w for w in action.get("warnings") or [] if "[confirm:" not in w]
    proposal.save(update_fields=["actions"])
    return proposal


def render_card(proposal, request=None):
    actions = []
    for index, action in enumerate(proposal.actions):
        result = None
        if proposal.status == Proposal.Status.CONFIRMED:
            results = (proposal.result or {}).get("results") or []
            result = results[index] if index < len(results) else None
        actions.append(
            {
                **action,
                "result": result,
                "preview_url": reverse("wagtail_agent_preview", args=[proposal.pk, index])
                if action.get("preview")
                else "",
            }
        )
    return render_to_string(
        "wagtail_agent/_card.html",
        {
            "proposal": proposal,
            "actions": actions,
            "error": (proposal.result or {}).get("error", ""),
            "typed_count": typed_count(proposal),
            "questions": questions(proposal) if proposal.is_pending else [],
            "confirm_url": reverse("wagtail_agent_confirm", args=[proposal.pk]),
            "cancel_url": reverse("wagtail_agent_cancel", args=[proposal.pk]),
        },
        request=request,
    )
