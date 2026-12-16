"""Claude, through Anthropic's official ``anthropic`` package (Messages API, streaming tool use)."""

from django.utils.translation import gettext as _

from .base import CLAUDE_MODELS
from .base import BaseClient
from .base import NotConfigured
from .base import ProviderError
from .base import TurnResult

# Models that accept the server-side fallback beta: if the model declines a
# request, the API retries it on a fallback model inside the same call.
FALLBACK_MODELS = ("claude-fable-5-2", "claude-fable-5-1", "claude-opus-5-5", "claude-opus-5", "claude-sonnet-5-5")
FALLBACK_BETA = "server-side-fallback-2026-07-01"
# Content blocks replayed to the model unchanged on the next request.
REPLAYED_BLOCKS = {"text", "thinking", "redacted_thinking", "tool_use"}
STOP_REASONS = {"end_turn": "end", "tool_use": "tool_use", "max_tokens": "max_tokens", "refusal": "refusal"}
JSON_RETRIES = 2


class ClaudeClient(BaseClient):
    def __init__(self, config):
        super().__init__(config)
        try:
            import anthropic  # noqa: PLC0415
        except ImportError as exc:  # pragma: no cover - a hard dependency
            msg = "Claude needs the anthropic package: pip install anthropic"
            raise NotConfigured(msg) from exc
        self.anthropic = anthropic
        kwargs = {"timeout": self.timeout, "max_retries": 2}
        if config["api_key"]:
            kwargs["api_key"] = config["api_key"]
        if config["base_url"]:
            kwargs["base_url"] = config["base_url"]
        try:
            # Without a key the SDK looks for ANTHROPIC_API_KEY or an `ant auth login` profile.
            self.client = anthropic.Anthropic(**kwargs)
        except anthropic.AnthropicError as exc:
            msg = _("No API key is set: add one in Settings → AI agent.")
            raise NotConfigured(msg) from exc
        # No key, and the SDK found no other credentials either.
        if not self.client.auth_headers and getattr(self.client, "_token_cache", None) is None:
            msg = _("No API key is set: add one in Settings → AI agent.")
            raise NotConfigured(msg)

    # --- requests ---------------------------------------------------------------

    def stream(self, system, messages, tools):
        model = self.config["model"]
        kwargs = {
            "model": model,
            "max_tokens": self.max_tokens,
            "system": system,
            "messages": to_claude(messages, model),
            # Caches the stable prefix (tools, system, earlier turns) between turns.
            "cache_control": {"type": "ephemeral"},
        }
        if tools:
            kwargs["tools"] = [
                {
                    "name": tool["name"],
                    "description": tool["description"],
                    "input_schema": tool["input_schema"],
                    # Inputs stream as they are written; the agent validates them before running a tool.
                    "eager_input_streaming": True,
                }
                for tool in tools
            ]
        effort = self.config.get("effort")
        if effort:
            kwargs["output_config"] = {"effort": effort}
        if model.startswith(FALLBACK_MODELS):
            kwargs["betas"] = [FALLBACK_BETA]
            kwargs["fallbacks"] = "default"

        attempts = 0
        replaying = True
        failed = TurnResult()  # the tokens of attempts that failed
        while True:
            stream, wrote = None, False
            try:
                with self._errors(), self.client.beta.messages.stream(**kwargs) as stream:
                    for event in stream:
                        if event.type == "text" and event.text:
                            wrote = True
                            yield {"type": "text", "text": event.text}
                    message = stream.get_final_message()
                break
            except ProviderError as exc:
                # Earlier reasoning (thinking blocks) is only accepted while the conversation
                # before it is unchanged, e.g. not after the site instructions were edited.
                # Send the conversation once more without it.
                if replaying and _rejected_thinking(exc):
                    replaying = False
                    kwargs["messages"] = to_claude(messages, model=None)
                    continue
                raise
            except ValueError as exc:
                # A tool input the SDK could not parse at all: ask again (bounded), unless
                # text was already shown, which a new answer would repeat.
                snapshot = getattr(stream, "_current_snapshot_or_none", lambda: None)()  # the message so far
                if snapshot is not None:
                    _add_tokens(failed, self._result(snapshot, model))
                attempts += 1
                if wrote or attempts > JSON_RETRIES:
                    error = ProviderError(_("The model sent an unreadable tool call. Try again."))
                    error.usage = failed
                    raise error from exc
        result = _add_tokens(self._result(message, model), failed)
        if message.stop_reason is None:  # the connection closed part way through the answer
            error = ProviderError(_("The AI provider ended the answer unexpectedly."))
            error.usage = result
            raise error
        yield {"type": "done", "result": result}

    def _result(self, message, model):
        text = "".join(block.text for block in message.content if block.type == "text")
        tool_calls = [
            {"id": block.id, "name": block.name, "arguments": block.input if isinstance(block.input, dict) else {}}
            for block in message.content
            if block.type == "tool_use"
        ]
        usage = message.usage
        served_by = getattr(message, "model", model) or model
        raw = None
        if served_by == model and all(block.type in REPLAYED_BLOCKS for block in message.content):
            raw = [block.model_dump(mode="json", exclude_none=True) for block in message.content]
        return TurnResult(
            text=text,
            tool_calls=tool_calls,
            stop_reason=STOP_REASONS.get(message.stop_reason, "end"),
            input_tokens=(usage.input_tokens or 0)
            + (getattr(usage, "cache_read_input_tokens", 0) or 0)
            + (getattr(usage, "cache_creation_input_tokens", 0) or 0),
            output_tokens=usage.output_tokens or 0,
            cached_tokens=getattr(usage, "cache_read_input_tokens", 0) or 0,
            raw=raw,
            model=served_by,
        )

    def list_models(self):
        with self._errors():
            listed = {model.id: model.display_name for model in self.client.models.list(limit=100).data}
        known = dict(CLAUDE_MODELS)
        return [(i, known.get(i, name or i)) for i, name in listed.items()]

    def _errors(self):
        return _ClaudeErrors(self.anthropic)


def _add_tokens(result, other):
    result.input_tokens += other.input_tokens
    result.output_tokens += other.output_tokens
    result.cached_tokens += other.cached_tokens
    return result


def _rejected_thinking(exc):
    cause = exc.__cause__
    text = str(getattr(cause, "message", "") or cause or "")
    return cause is not None and type(cause).__name__ == "BadRequestError" and "signature" in text.lower()


def to_claude(messages, model):
    """Neutral messages -> Messages API ``messages``. With ``model=None`` no raw blocks are replayed."""
    out = []
    for message in messages:
        role = message["role"]
        if role == "user":
            if message.get("images"):
                content = [
                    {"type": "image", "source": {"type": "base64", "media_type": i["media_type"], "data": i["data"]}}
                    for i in message["images"]
                ]
                content.append({"type": "text", "text": message["content"] or "…"})
                out.append({"role": "user", "content": content})
            else:
                out.append({"role": "user", "content": message["content"] or "…"})
        elif role == "assistant":
            if message.get("raw") and message.get("provider") == "anthropic" and message.get("model") == model:
                content = message["raw"]
            else:
                content = []
                if message.get("content"):
                    content.append({"type": "text", "text": message["content"]})
                content.extend(
                    {"type": "tool_use", "id": call["id"], "name": call["name"], "input": call["arguments"]}
                    for call in message.get("tool_calls") or []
                )
            out.append({"role": "assistant", "content": content or [{"type": "text", "text": "…"}]})
        elif role == "tool":
            result = {
                "type": "tool_result",
                "tool_use_id": message["tool_call_id"],
                "content": message["content"] or "(empty)",
            }
            if message.get("is_error"):
                result["is_error"] = True
            # All results of one assistant turn go back in a single user message.
            if out and out[-1]["role"] == "user" and isinstance(out[-1]["content"], list):
                out[-1]["content"].append(result)
            else:
                out.append({"role": "user", "content": [result]})
    return out


class _ClaudeErrors:
    """Turn the SDK's errors into ProviderError with a message an editor can act on."""

    def __init__(self, anthropic):
        self.anthropic = anthropic

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        if exc is None:
            return False
        a = self.anthropic
        if isinstance(exc, a.AuthenticationError):
            reason = _("The API key was rejected.")
        elif isinstance(exc, a.PermissionDeniedError):
            reason = _("The API key may not use this model (%(error)s).") % {"error": exc.message}
        elif isinstance(exc, a.NotFoundError):
            reason = _("Model not found (%(error)s).") % {"error": exc.message}
        elif isinstance(exc, a.RateLimitError):
            reason = _("The AI provider is rate limiting requests; try again in a minute.")
        elif isinstance(exc, a.BadRequestError):
            reason = _("The AI provider refused the request: %(error)s") % {"error": exc.message}
        elif isinstance(exc, a.APIStatusError):
            reason = _("The AI provider failed (HTTP %(status)s): %(error)s") % {
                "status": exc.status_code,
                "error": exc.message,
            }
        elif isinstance(exc, a.APIConnectionError):
            reason = _("Could not reach the AI provider (%(error)s).") % {"error": exc}
        elif isinstance(exc, a.AnthropicError):
            reason = str(exc)
        else:
            return False
        raise ProviderError(reason) from exc
