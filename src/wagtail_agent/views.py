import functools
import json
import logging
from pathlib import Path

from asgiref.sync import sync_to_async
from django.contrib import messages
from django.core.exceptions import PermissionDenied
from django.core.exceptions import ValidationError
from django.core.handlers.asgi import ASGIRequest
from django.core.paginator import Paginator
from django.db import transaction
from django.http import FileResponse
from django.http import Http404
from django.http import HttpResponse
from django.http import JsonResponse
from django.http import StreamingHttpResponse
from django.shortcuts import get_object_or_404
from django.shortcuts import redirect
from django.template.response import TemplateResponse
from django.urls import reverse
from django.utils import timezone
from django.utils import translation
from django.utils.translation import gettext as _
from django.utils.translation import ngettext
from django.views.decorators.http import require_POST
from wagtail.models import PreviewableMixin
from wagtail.models import Site

from . import __version__
from . import conf
from . import providers
from .agent import proposals
from .agent import run_turn
from .agent import uploads
from .agent.loop import tokens_today
from .agent.loop import tool_label
from .forms import ActivityFilterForm
from .forms import AgentSettingsForm
from .models import AgentSettings
from .models import AgentUpload
from .models import AuditEntry
from .models import Conversation
from .models import Message
from .models import Proposal
from .tools import AgentContext
from .tools import ToolError
from .tools import all_tools

RECENT_CONVERSATIONS = 50

logger = logging.getLogger(__name__)


@functools.cache
def asset_version():
    """Changes whenever the chat's CSS or JS changes, so browsers never run an old copy."""
    folder = Path(__file__).resolve().parent / "static" / "wagtail_agent"
    stamp = max((f.stat().st_mtime_ns for f in folder.iterdir() if f.is_file()), default=0)
    return f"{__version__}.{stamp // 1_000_000_000}"


def can_use(user):
    return user.is_active and (user.is_superuser or user.has_perm("wagtail_agent.use_agent"))


def _require_use(request):
    if not can_use(request.user):
        raise PermissionDenied


def _pk(value):
    """``value`` as a database id, or None if it can't be one."""
    try:
        pk = int(value)
    except (TypeError, ValueError):
        return None
    return pk if 0 < pk < 2**63 else None


def _conversation(request, conversation_id):
    return get_object_or_404(Conversation, pk=conversation_id, user=request.user)


# --- the chat -------------------------------------------------------------------


def display_items(conversation, request=None):
    """The conversation as the chat shows it: user bubbles, events, and assistant bubbles made of parts."""
    tools = all_tools()
    cards = {p.message_id: p for p in conversation.proposals.all()}
    live_uploads = set(conversation.uploads.values_list("pk", flat=True))
    calls = {}  # tool call id -> arguments
    shown_cards = set()
    items = []

    def assistant_parts():
        if not items or items[-1]["role"] != "assistant":
            items.append({"role": "assistant", "parts": []})
        return items[-1]["parts"]

    current = None
    for message in conversation.messages.all():
        if message.role == Message.Role.USER:
            files = [
                {**a, "url": reverse("wagtail_agent_upload_file", args=[a["upload_id"]])}
                for a in message.attachments or []
                if a.get("upload_id") in live_uploads
            ]
            items.append({"role": "user", "text": message.content, "files": files})
            continue
        if message.role == Message.Role.EVENT:
            if not (message.raw or {}).get("hidden"):
                items.append({"role": "event", "text": message.summary or message.content})
            continue
        parts = assistant_parts()
        if message.role == Message.Role.TOOL:
            tool = tools.get(message.tool_name)
            card = cards.get(current)
            if tool is not None and tool.kind == "write" and not message.is_error and card is not None:
                if card.pk not in shown_cards:
                    shown_cards.add(card.pk)
                    parts.append({"kind": "card", "html": proposals.render_card(card, request)})
                continue
            if message.tool_name == "preview_page" and not message.is_error:
                try:
                    data = json.loads(message.content).get("data") or {}
                except ValueError:
                    data = {}
                if data.get("preview_url"):
                    parts.append(
                        {
                            "kind": "preview",
                            "url": data.get("embed_url") or _embed_url_for(data["preview_url"]),
                            "open_url": data["preview_url"],
                            "title": data.get("title", ""),
                        }
                    )
                    continue
            if message.tool_name == "ask_user" and not message.is_error:
                arguments = calls.get(message.tool_call_id) or {}
                parts.append(
                    {
                        "kind": "choices",
                        "question": arguments.get("question", ""),
                        "options": arguments.get("options", []),
                    }
                )
                continue
            parts.append(
                {
                    "kind": "tool",
                    "label": tool_label(tool, message.tool_name),
                    "ok": not message.is_error,
                    "summary": message.summary,
                }
            )
            continue
        current = message.pk
        calls.update({c["id"]: c.get("arguments") or {} for c in message.tool_calls or []})
        if message.content:
            parts.append({"kind": "text", "text": message.content})
        if message.error:
            parts.append({"kind": "error", "text": message.error})
    return items


def _embed_url_for(view_draft_url):
    """The framable preview for a "View draft" link saved before previews had their own view."""
    from django.urls import Resolver404  # noqa: PLC0415
    from django.urls import resolve  # noqa: PLC0415

    try:
        page_id = resolve(view_draft_url).kwargs["page_id"]
    except (Resolver404, KeyError):
        return view_draft_url
    return reverse("wagtail_agent_page_preview", args=[page_id])


def _config_problem():
    try:
        providers.get_client()
    except providers.NotConfigured as exc:
        return str(exc)
    return ""


def chat(request, conversation_id=None):
    _require_use(request)
    conversation = _conversation(request, conversation_id) if conversation_id else None
    budget = conf.daily_budget()
    return TemplateResponse(
        request,
        "wagtail_agent/chat.html",
        {
            "page_title": _("AI assistant"),
            "conversation": conversation,
            "items": display_items(conversation, request) if conversation else [],
            "conversations": Conversation.objects.filter(user=request.user)[:RECENT_CONVERSATIONS],
            "config_problem": _config_problem(),
            "can_configure": request.user.is_superuser,
            "tokens_today": tokens_today(request.user),
            "budget": budget,
            "asset_version": asset_version(),
            "strings": {
                "thinking": _("Thinking…"),
                "stop": _("Stop"),
                "send": _("Send"),
                "stopped": _("Stopped."),
                "confirmQueued": _("Confirming as soon as this reply ends…"),
                "confirmGone": _("The card you confirmed is no longer waiting, so nothing was done."),
                "failed": _("The connection to the server was lost. Reload the page to see what was saved."),
                "tokens": _("%(today)s tokens used today"),
                "tokensOf": _("%(today)s of %(budget)s tokens used today"),
                "untitled": _("New conversation"),
                "preview": _("Preview"),
                "openPreview": _("Open the preview in a new tab"),
                "remove": _("Remove"),
                "uploading": _("Uploading…"),
                "waitUploads": _("Wait for the files to finish uploading."),
                "tooManyFiles": ngettext(
                    "Only %(count)s file can be added at once; the others were left out.",
                    "Only %(count)s files can be added at once; the others were left out.",
                    MAX_FILES,
                )
                % {"count": MAX_FILES},
            },
        },
    )


def messages_fragment(request, conversation_id):
    """The rendered messages of a conversation, to refresh the chat after a turn."""
    _require_use(request)
    conversation = _conversation(request, conversation_id)
    return TemplateResponse(request, "wagtail_agent/_messages.html", {"items": display_items(conversation, request)})


@require_POST
def send(request):
    """Run one turn and stream its events as server-sent events."""
    _require_use(request)
    text = (request.POST.get("message") or "").strip()
    if not text:
        return JsonResponse({"error": _("Write a message first.")}, status=400)
    if len(text) > 20000:
        return JsonResponse({"error": _("The message is too long.")}, status=400)
    conversation_id = request.POST.get("conversation")
    if conversation_id:
        conversation_id = _pk(conversation_id)
        if conversation_id is None:
            raise Http404
    ids = [_pk(i) for i in request.POST.getlist("attachments")]
    attachments = list(AgentUpload.objects.filter(pk__in=[i for i in ids if i], user=request.user))
    # A file sent in one conversation stays there: moving it would take it out of that conversation's history.
    elsewhere = any(a.conversation_id and a.conversation_id != conversation_id for a in attachments)
    if None in ids or len(attachments) != len(set(ids)) or elsewhere:
        return JsonResponse({"error": _("An attached file is no longer available. Attach it again.")}, status=400)
    if conversation_id:
        conversation = _conversation(request, conversation_id)
    else:
        conversation = Conversation.objects.create(user=request.user)
    context = _context(request, conversation)
    return _stream(context, lambda: run_turn(context, text, attachments))


MAX_FILES = 10


@require_POST
def upload(request):
    """Files dropped into the chat. Returns what was kept and what was refused."""
    _require_use(request)
    files = request.FILES.getlist("files")
    kept, refused = [], []
    too_many = ngettext(
        "Only %(count)s file can be added at once.", "Only %(count)s files can be added at once.", MAX_FILES
    ) % {"count": MAX_FILES}
    refused.extend({"name": uploaded.name, "error": too_many} for uploaded in files[MAX_FILES:])
    for uploaded in files[:MAX_FILES]:
        try:
            item = uploads.save_upload(request.user, uploaded)
        except ValidationError as exc:
            refused.append({"name": uploaded.name, "error": " ".join(exc.messages)})
            continue
        kept.append(
            {
                "id": item.pk,
                "name": item.name,
                "kind": item.kind,
                "url": reverse("wagtail_agent_upload_file", args=[item.pk]),
            }
        )
    return JsonResponse({"uploads": kept, "errors": refused})


def upload_file(request, upload_id):
    """An uploaded file, to its owner only (thumbnails in the chat and on cards)."""
    _require_use(request)
    item = get_object_or_404(AgentUpload, pk=upload_id, user=request.user)
    download = item.kind != AgentUpload.Kind.IMAGE or item.name.lower().endswith(".svg")
    response = FileResponse(item.file.open("rb"), as_attachment=download, filename=item.name)
    response["Content-Security-Policy"] = "default-src 'none'; style-src 'unsafe-inline'; sandbox"
    response["X-Content-Type-Options"] = "nosniff"
    return response


def _stream(context, turn, first=()):
    """Stream ``first`` events, then the turn's, as server-sent events."""
    conversation = context.conversation
    # The stream runs after the view returns: keep the admin's language and time zone.
    language = translation.get_language()
    zone = timezone.get_current_timezone()

    def events():
        with translation.override(language), timezone.override(zone):
            yield _sse(
                {
                    "type": "conversation",
                    "id": conversation.pk,
                    "url": reverse("wagtail_agent_conversation", args=[conversation.pk]),
                    "messages_url": reverse("wagtail_agent_messages", args=[conversation.pk]),
                }
            )
            for event in first:
                yield _sse(event)
            try:
                for event in turn():
                    yield _sse(event)
            except Exception:
                # A bug: end the stream as a failed turn does, so the chat shows it and the page reloads.
                logger.exception("wagtail-agent: a turn failed in conversation %s", conversation.pk)
                message = _("Something went wrong while answering. What was done so far is saved.")
                Message.objects.create(conversation=conversation, role=Message.Role.ASSISTANT, error=message)
                yield _sse({"type": "error", "message": message})
                yield _sse({"type": "done"})
            conversation.refresh_from_db(fields=["title"])
            yield _sse({"type": "title", "id": conversation.pk, "title": conversation.title})

    content = events()
    if isinstance(context.request, ASGIRequest):
        # Under ASGI (uvicorn, daphne) Django reads a synchronous stream to the end before
        # sending anything; an asynchronous one is sent as it comes.
        content = as_async(content)
    response = StreamingHttpResponse(content, content_type="text/event-stream; charset=utf-8")
    response["Cache-Control"] = "no-cache, no-transform"
    response["X-Accel-Buffering"] = "no"  # nginx: send events as they come
    return response


def framable(view):
    """Let the site show this view in a frame on its own pages, even if it sends X-Frame-Options: DENY.

    A preview is rendered through the site's middleware, which may already have set
    DENY, so the header is replaced rather than only filled in (like Wagtail's preview).
    """

    @functools.wraps(view)
    def wrapper(*args, **kwargs):
        response = view(*args, **kwargs)
        response["X-Frame-Options"] = "SAMEORIGIN"
        response.xframe_options_exempt = False
        return response

    return wrapper


_DONE = object()


def _next(iterator):
    return next(iterator, _DONE)


async def as_async(iterator):
    """A synchronous iterator as an asynchronous one, each step on Django's sync thread."""
    step = sync_to_async(_next, thread_sensitive=True)
    try:
        while True:
            chunk = await step(iterator)
            if chunk is _DONE:
                return
            yield chunk
    finally:
        # The page was closed or the stream ended: let the turn save what it has.
        await sync_to_async(iterator.close, thread_sensitive=True)()


def _context(request, conversation):
    return AgentContext(
        user=request.user, request=request, conversation=conversation, site=Site.find_for_request(request)
    )


def _proposal(request, proposal_id):
    return get_object_or_404(Proposal, pk=proposal_id, conversation__user=request.user)


@require_POST
def confirm(request, proposal_id):
    """Apply a card, then let the agent carry on, streamed like a message."""
    _require_use(request)
    proposal = _proposal(request, proposal_id)
    if not proposal.is_pending:
        return JsonResponse(
            {"error": _("This card is no longer waiting."), "html": proposals.render_card(proposal, request)},
            status=409,
        )
    expected = proposals.typed_count(proposal)
    if expected and request.POST.get("typed", "").strip() != str(expected):
        return JsonResponse({"error": _("Type %(count)s to confirm the delete.") % {"count": expected}}, status=400)
    try:
        answers = json.loads(request.POST.get("answers") or "{}")
    except ValueError:
        answers = {}
    context = _context(request, proposal.conversation)
    last_user = proposal.conversation.messages.filter(role=Message.Role.USER).last()
    proposal = proposals.apply(
        context,
        proposal.pk,
        prompt=last_user.content if last_user else "",
        answers=answers if isinstance(answers, dict) else None,
    )
    if not proposal.applied:  # another request decided the card meanwhile; its turn carries on
        return JsonResponse(
            {"error": _("This card is no longer waiting."), "html": proposals.render_card(proposal, request)},
            status=409,
        )
    card = {"type": "card", "id": proposal.pk, "html": proposals.render_card(proposal, request)}
    return _stream(context, lambda: run_turn(context), first=[card])


@require_POST
def cancel(request, proposal_id):
    _require_use(request)
    proposal = _proposal(request, proposal_id)
    proposal = proposals.cancel(_context(request, proposal.conversation), proposal)
    return JsonResponse({"id": proposal.pk, "html": proposals.render_card(proposal, request)})


@framable
def preview(request, proposal_id, index):
    """The page a card would create or change, rendered by the site without saving it."""
    _require_use(request)
    proposal = _proposal(request, proposal_id)
    if index >= len(proposal.actions):
        raise Http404
    action = proposal.actions[index]
    tool = all_tools().get(action["tool"])
    if tool is None or tool.kind != "write":
        raise Http404
    context = _context(request, proposal.conversation)
    with transaction.atomic():
        try:
            obj = tool.preview_object(context, action["arguments"])
        except ToolError as exc:
            return HttpResponse(str(exc), content_type="text/plain; charset=utf-8", status=400)
        if not isinstance(obj, PreviewableMixin) or not obj.is_previewable():
            raise Http404
        response = obj.make_preview_request(request, obj.default_preview_mode)
        if hasattr(response, "render"):
            response.render()
        transaction.set_rollback(True)  # a preview never writes
    return response


def _sse(event):
    return f"data: {json.dumps(event, ensure_ascii=False)}\n\n"


@require_POST
def delete_conversation(request, conversation_id):
    _require_use(request)
    _conversation(request, conversation_id).delete()
    messages.success(request, _("Conversation deleted."))
    return redirect("wagtail_agent_chat")


# --- settings (superusers) ----------------------------------------------------------------


def _require_superuser(request):
    if not request.user.is_superuser:
        raise PermissionDenied


def agent_settings(request):
    """Set up the provider, key, model and site instructions; test the connection; save."""
    _require_superuser(request)
    stored = AgentSettings.load()
    current = providers.load_config(stored=stored)
    fixed = current["fixed"]
    test = None
    if request.method == "POST":
        form = AgentSettingsForm(request.POST, instance=stored, fixed=fixed, config=current)
        if form.is_valid():
            if "test" in request.POST:
                config = providers.load_config(stored=form.save(commit=False))
                refused = _saved_key_refused(config, current, request.POST.get("api_key", "").strip())
                if refused:
                    test = {"ok": False, "output": "", "seconds": 0.0, "tokens": 0, "models": [], "label": ""}
                    test["error"] = refused
                else:
                    test = check_connection(config)
                # Keep what was typed so "Save" doesn't need the key pasted again. A locked field
                # shows the saved value instead of the typed one: never render it.
                if "api_key" not in form.fixed:
                    form.fields["api_key"].widget.render_value = True
            else:
                form.save()
                messages.success(request, _("AI agent settings saved."))
                return redirect(request.path)
    else:
        form = AgentSettingsForm(instance=stored, fixed=fixed, config=current)
    return TemplateResponse(
        request,
        "wagtail_agent/settings.html",
        {
            "page_title": _("AI agent settings"),
            "form": form,
            "test": test,
            "providers": {
                key: {
                    "model": p.default_model,
                    "base_url": p.base_url,
                    "key_url": p.key_url,
                    "models": [list(choice) for choice in p.models],
                    "live": p.api in ("openai", "anthropic"),
                }
                for key, p in providers.PROVIDERS.items()
                if p.api != "scripted"
            },
            "key_from_env": bool(conf.env(conf.API_KEY_ENV)),  # it wins over settings' API_KEY
            "env_name": conf.API_KEY_ENV,
            "found_models": [list(m) for m in test["models"]] if test else [],
            "has_saved_key": bool(stored.api_key) or "api_key" in fixed,
        },
    )


@framable
def page_preview(request, page_id):
    """A page's latest draft, rendered by the site, for the chat's preview frame."""
    from wagtail.permission_policies.pages import PagePermissionPolicy  # noqa: PLC0415

    _require_use(request)
    page = get_object_or_404(PagePermissionPolicy().explorable_instances(request.user), pk=page_id).specific
    perms = page.permissions_for_user(request.user)
    if not (perms.can_edit() or perms.can_publish()):
        raise PermissionDenied
    draft = page.get_latest_revision_as_object()
    if not draft.is_previewable():
        raise Http404
    response = draft.make_preview_request(request, draft.default_preview_mode)
    if hasattr(response, "render"):
        response.render()
    return response


def _saved_key_refused(config, saved, typed_key):
    """Why ``config`` may not be used: it would send the saved key, or the one in settings, to another address."""
    if (typed_key and "api_key" not in config["fixed"]) or config["base_url"] == saved["base_url"]:
        return ""
    return _(
        "The saved API key is only sent to the saved API address. Paste the key to use another address, "
        "or save the settings first."
    )


def check_connection(config):
    """Ask the model for a one-word answer. Returns ok, output, seconds, tokens, label, models, error."""
    import time  # noqa: PLC0415

    result = {"ok": False, "output": "", "seconds": 0.0, "tokens": 0, "models": [], "error": "", "label": ""}
    started = time.monotonic()
    try:
        client = providers.get_client({**config, "enabled": True})
        result["label"] = client.label
        answer = client.complete("Reply with one word.", "Say OK.")
        result["output"] = answer.text if answer else ""
        result["tokens"] = (answer.input_tokens + answer.output_tokens) if answer else 0
        result["ok"] = True
    except providers.ProviderError as exc:
        result["error"] = str(exc)
        return result
    finally:
        result["seconds"] = round(time.monotonic() - started, 1)
    try:
        result["models"] = client.list_models()
    except providers.ProviderError:
        pass
    return result


def agent_models(request):
    """The models a provider offers the key in the form (or the saved key), as JSON."""
    _require_superuser(request)
    if request.method != "POST":
        raise Http404
    stored = AgentSettings.load()
    saved = providers.load_config(stored=stored)
    provider = request.POST.get("provider", "")
    if provider not in providers.PROVIDERS or provider == "scripted":
        return JsonResponse({"models": [], "error": "Unknown provider."}, status=400)
    key = request.POST.get("api_key", "").strip()
    if not key and provider == stored.provider:
        key = stored.api_key
    candidate = AgentSettings(
        provider=provider, api_key=key, base_url=request.POST.get("base_url", "").strip(), model="-", enabled=True
    )
    config = providers.load_config(stored=candidate)
    if config["provider"] != provider:  # the provider is fixed in settings
        config = saved
    refused = _saved_key_refused(config, saved, request.POST.get("api_key", "").strip())
    if refused:
        if provider != "openrouter":
            return JsonResponse({"models": [], "error": refused})
        config = {**config, "api_key": ""}  # OpenRouter lists its models without a key
    models, error = providers.list_models(config)
    return JsonResponse({"models": [list(m) for m in models], "error": error})


# --- activity report (superusers) -------------------------------------------------------------


def activity(request):
    _require_superuser(request)
    form = ActivityFilterForm(request.GET or None)
    entries = form.filter(AuditEntry.objects.select_related("user"))
    page = Paginator(entries, 50).get_page(request.GET.get("p"))
    query = request.GET.copy()
    query.pop("p", None)
    return TemplateResponse(
        request,
        "wagtail_agent/activity.html",
        {"page_title": _("AI agent activity"), "form": form, "page": page, "query": query.urlencode()},
    )
