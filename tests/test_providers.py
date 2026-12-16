import io
import json
from types import SimpleNamespace

import pytest

from wagtail_agent.models import AgentSettings
from wagtail_agent.providers import NotConfigured
from wagtail_agent.providers import ProviderError
from wagtail_agent.providers import get_client
from wagtail_agent.providers import load_config
from wagtail_agent.providers.chat import ChatClient
from wagtail_agent.providers.chat import to_chat
from wagtail_agent.providers.claude import ClaudeClient
from wagtail_agent.providers.claude import to_claude

HISTORY = [
    {"role": "user", "content": "Find news"},
    {
        "role": "assistant",
        "content": "Looking.",
        "tool_calls": [{"id": "t1", "name": "search_pages", "arguments": {"query": "news"}}],
        "raw": [{"type": "thinking", "thinking": "", "signature": "sig"}, {"type": "text", "text": "Looking."}],
        "provider": "anthropic",
        "model": "claude-opus-5-5",
    },
    {"role": "tool", "tool_call_id": "t1", "name": "search_pages", "content": '{"data": []}', "is_error": False},
]


def test_settings_override_the_admin(db, settings, monkeypatch):
    stored = AgentSettings(provider="openai", api_key="admin-key", model="gpt-x", instructions="Be kind.")
    settings.WAGTAIL_AGENT = {}
    config = load_config(stored=stored)
    assert (config["provider"], config["api_key"], config["model"]) == ("openai", "admin-key", "gpt-x")
    assert config["base_url"] == "https://api.openai.com/v1"
    assert config["fixed"] == set()

    settings.WAGTAIL_AGENT = {"PROVIDER": "anthropic", "MODEL": "claude-haiku-5-5"}
    monkeypatch.setenv("WAGTAIL_AGENT_API_KEY", "env-key")
    config = load_config(stored=stored)
    assert (config["provider"], config["api_key"], config["model"]) == ("anthropic", "env-key", "claude-haiku-5-5")
    assert config["fixed"] == {"provider", "model", "api_key"}
    assert config["enabled"] is True


def test_missing_settings_are_explained(db, settings):
    settings.WAGTAIL_AGENT = {}
    stored = AgentSettings(provider="groq")
    with pytest.raises(NotConfigured, match="No API key"):
        get_client(load_config(stored=stored))
    stored.enabled = False
    with pytest.raises(NotConfigured, match="switched off"):
        get_client(load_config(stored=stored))


# --- OpenAI-compatible -------------------------------------------------------------


def test_to_chat():
    out = to_chat("system!", HISTORY)
    assert out[0] == {"role": "system", "content": "system!"}
    assert out[2]["tool_calls"][0] == {
        "id": "t1",
        "type": "function",
        "function": {"name": "search_pages", "arguments": '{"query": "news"}'},
    }
    assert out[3] == {"role": "tool", "tool_call_id": "t1", "content": '{"data": []}'}


def sse(*events):
    lines = [f"data: {json.dumps(e)}\n\n".encode() for e in events] + [b"data: [DONE]\n\n"]
    return io.BytesIO(b"".join(lines))


def test_chat_client_streams_text_and_tool_calls(monkeypatch):
    sent = {}

    def fake_request(self, url, payload=None, headers=None, method="POST"):
        sent.update(url=url, payload=payload, headers=headers)
        return sse(
            {"choices": [{"delta": {"content": "Hel"}}]},
            {"choices": [{"delta": {"content": "lo"}}]},
            {
                "choices": [
                    {
                        "delta": {
                            "tool_calls": [
                                {"index": 0, "id": "c1", "function": {"name": "get_page", "arguments": '{"page_'}}
                            ]
                        }
                    }
                ]
            },
            {
                "choices": [
                    {
                        "delta": {"tool_calls": [{"index": 0, "function": {"arguments": 'id": 4}'}}]},
                        "finish_reason": "tool_calls",
                    }
                ]
            },
            {"choices": [], "usage": {"prompt_tokens": 50, "completion_tokens": 7}},
        )

    monkeypatch.setattr(ChatClient, "request", fake_request)
    client = ChatClient({"provider": "openai", "api_key": "k", "model": "gpt-x", "base_url": "https://x/v1"})
    tool = {"name": "get_page", "description": "d", "input_schema": {"type": "object"}}
    events = list(client.stream("sys", [{"role": "user", "content": "hi"}], [tool]))
    assert [e["text"] for e in events if e["type"] == "text"] == ["Hel", "lo"]
    result = events[-1]["result"]
    assert result.text == "Hello"
    assert result.tool_calls == [{"id": "c1", "name": "get_page", "arguments": {"page_id": 4}}]
    assert (result.stop_reason, result.input_tokens, result.output_tokens) == ("tool_use", 50, 7)
    assert sent["url"] == "https://x/v1/chat/completions"
    assert sent["payload"]["tools"][0]["function"]["name"] == "get_page"
    assert sent["headers"]["Authorization"] == "Bearer k"


# --- Claude ------------------------------------------------------------------------


def test_to_claude_replays_raw_content_only_to_the_same_model():
    same = to_claude(HISTORY, "claude-opus-5-5")
    assert same[1]["content"][0]["type"] == "thinking"
    assert same[2] == {
        "role": "user",
        "content": [{"type": "tool_result", "tool_use_id": "t1", "content": '{"data": []}'}],
    }
    other = to_claude(HISTORY, "claude-sonnet-5-5")
    assert other[1]["content"] == [
        {"type": "text", "text": "Looking."},
        {"type": "tool_use", "id": "t1", "name": "search_pages", "input": {"query": "news"}},
    ]


class Block(SimpleNamespace):
    def model_dump(self, **kwargs):
        return dict(self.__dict__)


class FakeStream:
    def __init__(self, message):
        self.message = message

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def __iter__(self):
        yield SimpleNamespace(type="text", text="Hi ")
        yield SimpleNamespace(type="text", text="there")

    def get_final_message(self):
        return self.message


def test_claude_client_streams_and_reads_tool_calls(monkeypatch):
    message = SimpleNamespace(
        content=[
            Block(type="text", text="Hi there"),
            Block(type="tool_use", id="tu1", name="get_page", input={"page_id": 3}),
        ],
        stop_reason="tool_use",
        model="claude-opus-5-5",
        usage=SimpleNamespace(
            input_tokens=10, output_tokens=5, cache_read_input_tokens=90, cache_creation_input_tokens=0
        ),
    )
    client = ClaudeClient(
        {"provider": "anthropic", "api_key": "k", "model": "claude-opus-5-5", "base_url": "", "effort": "high"}
    )
    sent = {}

    def fake_stream(**kwargs):
        sent.update(kwargs)
        return FakeStream(message)

    monkeypatch.setattr(client.client.beta.messages, "stream", fake_stream)
    tool = {"name": "get_page", "description": "d", "input_schema": {"type": "object"}}
    events = list(client.stream("sys", [{"role": "user", "content": "hi"}], [tool]))
    assert [e["text"] for e in events if e["type"] == "text"] == ["Hi ", "there"]
    result = events[-1]["result"]
    assert result.tool_calls == [{"id": "tu1", "name": "get_page", "arguments": {"page_id": 3}}]
    assert (result.stop_reason, result.input_tokens, result.output_tokens) == ("tool_use", 100, 5)
    assert result.raw[1]["type"] == "tool_use"
    assert sent["tools"][0]["eager_input_streaming"] is True
    assert sent["fallbacks"] == "default"
    assert sent["output_config"] == {"effort": "high"}
    assert sent["cache_control"] == {"type": "ephemeral"}


def test_claude_retries_without_old_reasoning_when_it_is_rejected(monkeypatch):
    import anthropic
    import httpx2

    message = SimpleNamespace(
        content=[Block(type="text", text="ok")],
        stop_reason="end_turn",
        model="claude-opus-5-5",
        usage=SimpleNamespace(
            input_tokens=1, output_tokens=1, cache_read_input_tokens=0, cache_creation_input_tokens=0
        ),
    )
    client = ClaudeClient({"provider": "anthropic", "api_key": "k", "model": "claude-opus-5-5", "base_url": ""})
    sent = []

    def fake_stream(**kwargs):
        sent.append(kwargs["messages"])
        if len(sent) == 1:
            response = httpx2.Response(400, request=httpx2.Request("POST", "https://api.anthropic.com/v1/messages"))
            raise anthropic.BadRequestError(
                "messages.1.content.0: Invalid `signature` in `thinking` block", response=response, body=None
            )
        return FakeStream(message)

    monkeypatch.setattr(client.client.beta.messages, "stream", fake_stream)
    events = list(client.stream("sys", HISTORY, []))
    assert events[-1]["result"].text == "ok"
    assert sent[0][1]["content"][0]["type"] == "thinking"  # first try: the reasoning replayed
    assert sent[1][1]["content"][0] == {"type": "text", "text": "Looking."}  # retry: without it


def test_chat_client_reads_odd_chunks(monkeypatch):
    client = ChatClient({"provider": "custom", "api_key": "k", "model": "m", "base_url": "https://x/v1"})
    monkeypatch.setattr(ChatClient, "request", lambda self, *args, **kwargs: sse([1, 2], {"choices": []}))
    assert list(client.stream("sys", [{"role": "user", "content": "hi"}], []))[-1]["type"] == "done"
    monkeypatch.setattr(ChatClient, "request", lambda self, *args, **kwargs: sse({"error": "Rate limit exceeded"}))
    with pytest.raises(ProviderError, match="Rate limit exceeded"):
        list(client.stream("sys", [{"role": "user", "content": "hi"}], []))


def test_an_answer_cut_off_without_its_end_is_an_error(monkeypatch):
    chat = ChatClient({"provider": "custom", "api_key": "k", "model": "m", "base_url": "https://x/v1"})
    cut = io.BytesIO(b'data: {"choices": [{"delta": {"content": "The answer is"}}]}\n\n')
    monkeypatch.setattr(ChatClient, "request", lambda self, *args, **kwargs: cut)
    with pytest.raises(ProviderError, match="ended the answer unexpectedly"):
        list(chat.stream("sys", [{"role": "user", "content": "hi"}], []))

    message = SimpleNamespace(
        content=[Block(type="text", text="Hi there")],
        stop_reason=None,
        model="claude-opus-5-5",
        usage=SimpleNamespace(
            input_tokens=1, output_tokens=1, cache_read_input_tokens=0, cache_creation_input_tokens=0
        ),
    )
    claude = ClaudeClient({"provider": "anthropic", "api_key": "k", "model": "claude-opus-5-5", "base_url": ""})
    monkeypatch.setattr(claude.client.beta.messages, "stream", lambda **kwargs: FakeStream(message))
    with pytest.raises(ProviderError, match="ended the answer unexpectedly"):
        list(claude.stream("sys", [{"role": "user", "content": "hi"}], []))


def test_chat_client_reads_parallel_tool_calls_without_index(monkeypatch):
    def part(call_id, arguments):
        return {
            "choices": [{"delta": {"tool_calls": [{"id": call_id, "function": {"name": "get_page", **arguments}}]}}]
        }

    monkeypatch.setattr(
        ChatClient,
        "request",
        lambda self, *args, **kwargs: sse(
            part("a", {"arguments": '{"page_id": 1}'}),
            part("b", {"arguments": '{"page_'}),
            {"choices": [{"delta": {"tool_calls": [{"function": {"arguments": 'id": 2}'}}]}}]},
            {"choices": [{"delta": {}, "finish_reason": "tool_calls"}]},
        ),
    )
    client = ChatClient({"provider": "gemini", "api_key": "k", "model": "m", "base_url": "https://x/v1"})
    result = list(client.stream("sys", [{"role": "user", "content": "hi"}], []))[-1]["result"]
    assert result.tool_calls == [
        {"id": "a", "name": "get_page", "arguments": {"page_id": 1}},
        {"id": "b", "name": "get_page", "arguments": {"page_id": 2}},
    ]


class BadJsonStream(FakeStream):
    """Sends ``texts``, then fails like the SDK on a tool input it cannot parse."""

    def __init__(self, texts, snapshot):
        self.texts, self.snapshot = texts, snapshot

    def __iter__(self):
        for text in self.texts:
            yield SimpleNamespace(type="text", text=text)
        raise ValueError("Unable to parse tool parameter JSON from model.")

    def _current_snapshot_or_none(self):
        return self.snapshot


def test_claude_asks_again_for_an_unreadable_tool_call_only_before_writing(monkeypatch):
    usage = SimpleNamespace(input_tokens=7, output_tokens=3, cache_read_input_tokens=0, cache_creation_input_tokens=0)
    snapshot = SimpleNamespace(content=[], stop_reason=None, model="claude-opus-5-5", usage=usage)
    message = SimpleNamespace(
        content=[Block(type="text", text="Hi there")], stop_reason="end_turn", model="claude-opus-5-5", usage=usage
    )
    client = ClaudeClient({"provider": "anthropic", "api_key": "k", "model": "claude-opus-5-5", "base_url": ""})
    streams = [BadJsonStream([], snapshot), FakeStream(message)]
    monkeypatch.setattr(client.client.beta.messages, "stream", lambda **kwargs: streams.pop(0))
    events = list(client.stream("sys", [{"role": "user", "content": "hi"}], []))
    assert [e["text"] for e in events if e["type"] == "text"] == ["Hi ", "there"]
    assert (events[-1]["result"].input_tokens, events[-1]["result"].output_tokens) == (14, 6)  # both requests

    # Text already shown: asking again would show it twice.
    streams = [BadJsonStream(["Hello"], snapshot), FakeStream(message)]
    events = []
    with pytest.raises(ProviderError, match="unreadable tool call") as error:
        events.extend(client.stream("sys", [{"role": "user", "content": "hi"}], []))
    assert events == [{"type": "text", "text": "Hello"}]
    assert len(streams) == 1
    assert (error.value.usage.input_tokens, error.value.usage.output_tokens) == (7, 3)
