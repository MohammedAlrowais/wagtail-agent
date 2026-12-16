"""Any API that follows OpenAI's chat completions format, with streamed tool calls.

Covers OpenAI, Google Gemini, Groq, OpenRouter and other compatible APIs.
"""

import http.client
import json
import re

from django.utils.translation import gettext as _

from .base import BaseClient
from .base import ProviderError
from .base import TurnResult

DONE = object()  # the stream's end marker, ``data: [DONE]``
FINISH_REASONS = {"stop": "end", "tool_calls": "tool_use", "length": "max_tokens", "content_filter": "filtered"}

# Models that don't write text: speech, images, embeddings, moderation...
NOT_TEXT = re.compile(
    r"embed|whisper|tts|audio|realtime|transcri|dall-e|gpt-image|imagen|veo|sora|lyria|moderation|guard|aqa"
    r"|babbage|davinci",
    re.IGNORECASE,
)


class ChatClient(BaseClient):
    def __init__(self, config):
        super().__init__(config)
        self.headers = {"Authorization": f"Bearer {config['api_key']}"}
        if config["provider"] == "openrouter":
            self.headers["X-Title"] = "wagtail-agent"

    def stream(self, system, messages, tools):
        payload = {
            "model": self.config["model"],
            "messages": to_chat(system, messages),
            "stream": True,
            "stream_options": {"include_usage": True},
            "max_completion_tokens": self.max_tokens,
        }
        if tools:
            payload["tools"] = [
                {
                    "type": "function",
                    "function": {
                        "name": tool["name"],
                        "description": tool["description"],
                        "parameters": tool["input_schema"],
                    },
                }
                for tool in tools
            ]
        response = self.request(f"{self.config['base_url']}/chat/completions", payload, self.headers)
        text, calls, finish, usage = [], {}, None, {}
        with response:
            for data in read_events(response):
                if data is DONE:
                    finish = finish or "stop"
                    break
                if not isinstance(data, dict):
                    continue
                if data.get("error"):
                    error = data["error"]
                    raise ProviderError(str(isinstance(error, dict) and error.get("message") or error)[:500])
                if data.get("usage"):
                    usage = data["usage"]
                for choice in data.get("choices") or []:
                    delta = choice.get("delta") or {}
                    if delta.get("content"):
                        text.append(delta["content"])
                        yield {"type": "text", "text": delta["content"]}
                    for part in delta.get("tool_calls") or []:
                        call = calls.setdefault(call_index(calls, part), {"id": "", "name": "", "arguments": ""})
                        call["id"] = part.get("id") or call["id"]
                        function = part.get("function") or {}
                        call["name"] = function.get("name") or call["name"]
                        call["arguments"] += function.get("arguments") or ""
                    if choice.get("finish_reason"):
                        finish = choice["finish_reason"]

        if finish is None:  # the connection closed part way through the answer
            raise ProviderError(_("The AI provider ended the answer unexpectedly."))
        tool_calls = []
        for index in sorted(calls):
            call = calls[index]
            try:
                arguments = json.loads(call["arguments"] or "{}")
            except ValueError:
                arguments = {"__invalid_json__": call["arguments"]}
            tool_calls.append({"id": call["id"] or f"call_{index}", "name": call["name"], "arguments": arguments})
        stop = FINISH_REASONS.get(finish, "end")
        if tool_calls and stop == "end":
            stop = "tool_use"  # some APIs say "stop" after tool calls
        yield {
            "type": "done",
            "result": TurnResult(
                text="".join(text),
                tool_calls=tool_calls,
                stop_reason=stop,
                input_tokens=int(usage.get("prompt_tokens") or 0),
                output_tokens=int(usage.get("completion_tokens") or 0),
                cached_tokens=int((usage.get("prompt_tokens_details") or {}).get("cached_tokens") or 0),
                model=self.config["model"],
            ),
        }

    def list_models(self):
        headers = self.headers if self.config["api_key"] else {}
        with self.request(f"{self.config['base_url']}/models", headers=headers, method="GET") as response:
            try:
                data = json.loads(response.read().decode("utf-8"))
            except (ValueError, OSError, http.client.HTTPException):
                data = None
        if not isinstance(data, dict):
            raise ProviderError(_("The API address did not answer like an OpenAI-compatible API. Check the address."))
        models = []
        for item in data.get("data") or []:
            if not isinstance(item, dict) or not item.get("id"):
                continue
            model_id = item["id"].removeprefix("models/")  # Gemini lists "models/gemini-..."
            if NOT_TEXT.search(model_id):
                continue
            name = item.get("name") or model_id
            models.append((model_id, name if name == model_id else f"{name} ({model_id})"))
        return sorted(set(models), key=lambda m: m[1].lower())


def call_index(calls, part):
    """Which call a streamed tool-call part belongs to: by ``index``, or by ``id`` for APIs that send none."""
    if part.get("index") is not None:
        return part["index"]
    for index, call in calls.items():
        if part.get("id") and call["id"] == part["id"]:
            return index
    if part.get("id") or not calls:
        return max(calls, default=-1) + 1  # a new call
    return max(calls)  # more of the last call


def to_chat(system, messages):
    """Neutral messages -> chat completions ``messages``."""
    out = [{"role": "system", "content": system}]
    for message in messages:
        role = message["role"]
        if role == "user":
            if message.get("images"):
                content = [{"type": "text", "text": message["content"]}]
                content += [
                    {"type": "image_url", "image_url": {"url": f"data:{i['media_type']};base64,{i['data']}"}}
                    for i in message["images"]
                ]
                out.append({"role": "user", "content": content})
            else:
                out.append({"role": "user", "content": message["content"]})
        elif role == "assistant":
            entry = {"role": "assistant", "content": message.get("content") or None}
            if message.get("tool_calls"):
                entry["tool_calls"] = [
                    {
                        "id": call["id"],
                        "type": "function",
                        "function": {"name": call["name"], "arguments": json.dumps(call["arguments"])},
                    }
                    for call in message["tool_calls"]
                ]
            elif not entry["content"]:
                entry["content"] = "…"
            out.append(entry)
        elif role == "tool":
            out.append({"role": "tool", "tool_call_id": message["tool_call_id"], "content": message["content"]})
    return out


def read_events(response):
    """``sse_events``, with a connection lost or timed out part way through as a ProviderError."""
    try:
        yield from sse_events(response)
    except (OSError, http.client.HTTPException) as exc:
        msg = _("Could not reach the AI provider (%(error)s).") % {"error": exc}
        raise ProviderError(msg) from exc


def sse_events(response):
    """The JSON objects of a server-sent event stream, then ``DONE`` if it ends with ``data: [DONE]``."""
    for raw_line in response:
        line = raw_line.decode("utf-8", "replace").strip()
        if not line.startswith("data:"):
            continue
        data = line[5:].strip()
        if data == "[DONE]":
            yield DONE
            return
        try:
            yield json.loads(data)
        except ValueError:
            continue
