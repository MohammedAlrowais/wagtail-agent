import json
import shutil
import subprocess
from pathlib import Path

import pytest
from django.urls import reverse

from wagtail_agent.models import AuditEntry
from wagtail_agent.models import Conversation
from wagtail_agent.models import Message


def stream_events(response):
    body = b"".join(response.streaming_content).decode()
    return [json.loads(chunk[len("data: ") :]) for chunk in body.split("\n\n") if chunk.startswith("data: ")]


def test_chat_page_access(client, superuser, editor, outsider, home):
    url = reverse("wagtail_agent_chat")
    client.force_login(outsider)
    assert client.get(url).status_code in (302, 403)
    assert b"AI assistant" not in client.get(reverse("wagtailadmin_home")).content
    client.force_login(editor)
    response = client.get(url)
    assert response.status_code == 200
    assert b'data-controller="wagtail-agent-chat"' in response.content
    assert b"AI assistant" in client.get(reverse("wagtailadmin_home")).content


def test_send_streams_a_turn(client, editor, news, script):
    script[:] = [
        {"tool_calls": [{"name": "search_pages", "arguments": {"query": "poetry"}}]},
        {"text": "Poetry night is a draft."},
    ]
    client.force_login(editor)
    response = client.post(reverse("wagtail_agent_send"), {"message": "Is poetry night live?"})
    assert response["Content-Type"].startswith("text/event-stream")
    events = stream_events(response)
    conversation = Conversation.objects.get()
    assert conversation.user == editor
    assert events[0]["type"] == "conversation"
    assert events[0]["id"] == conversation.pk
    assert [e["type"] for e in events][-2:] == ["done", "title"]
    assert events[-1]["title"] == "Is poetry night live?"

    fragment = client.get(reverse("wagtail_agent_messages", args=[conversation.pk]))
    assert b"Poetry night is a draft." in fragment.content
    assert b"Search pages" in fragment.content

    # The next message continues the same conversation.
    script[:] = [{"text": "Yes."}]
    stream_events(client.post(reverse("wagtail_agent_send"), {"message": "Sure?", "conversation": conversation.pk}))
    assert Conversation.objects.count() == 1
    assert conversation.messages.filter(role="user").count() == 2


def test_conversations_are_private(client, editor, superuser, home):
    other = Conversation.objects.create(user=superuser, title="Admin's")
    client.force_login(editor)
    assert client.get(reverse("wagtail_agent_conversation", args=[other.pk])).status_code == 404
    assert client.get(reverse("wagtail_agent_messages", args=[other.pk])).status_code == 404
    response = client.post(reverse("wagtail_agent_send"), {"message": "hi", "conversation": other.pk})
    assert response.status_code == 404
    assert client.post(reverse("wagtail_agent_delete", args=[other.pk])).status_code == 404
    assert Message.objects.count() == 0


def test_empty_message(client, editor, home):
    client.force_login(editor)
    assert client.post(reverse("wagtail_agent_send"), {"message": "  "}).status_code == 400


def test_delete_conversation(client, editor, home):
    conversation = Conversation.objects.create(user=editor, title="Old")
    client.force_login(editor)
    response = client.post(reverse("wagtail_agent_delete", args=[conversation.pk]))
    assert response.status_code == 302
    assert not Conversation.objects.exists()


@pytest.mark.parametrize("name", ["wagtail_agent_settings", "wagtail_agent_activity"])
def test_superuser_pages(client, editor, superuser, home, name):
    client.force_login(editor)
    assert client.get(reverse(name)).status_code in (302, 403)
    client.force_login(superuser)
    assert client.get(reverse(name)).status_code == 200


def test_settings_test_connection(client, superuser, home, script):
    script[:] = [{"text": "OK"}]
    client.force_login(superuser)
    response = client.post(reverse("wagtail_agent_settings"), {"test": "1", "enabled": "on", "model": ""})
    assert response.status_code == 200
    assert response.context["test"]["ok"] is True
    assert response.context["test"]["output"] == "OK"


def test_activity_filters(client, superuser, editor, home):
    AuditEntry.objects.create(user=editor, tool="search_pages", kind="read", summary="3 pages", prompt="news?")
    AuditEntry.objects.create(user=superuser, tool="list_users", kind="read", summary="2 users", prompt="users?")
    client.force_login(superuser)
    response = client.get(reverse("wagtail_agent_activity"), {"tool": "list_users"})
    assert [e.tool for e in response.context["page"].object_list] == ["list_users"]
    response = client.get(reverse("wagtail_agent_activity"), {"user": editor.pk})
    assert [e.tool for e in response.context["page"].object_list] == ["search_pages"]
    # A field that isn't valid is shown with its error; the others still filter.
    response = client.get(reverse("wagtail_agent_activity"), {"tool": "list_users", "date_from": "16/12/2026"})
    assert [e.tool for e in response.context["page"].object_list] == ["list_users"]
    assert response.context["form"].errors["date_from"]


def test_settings_show_values_fixed_in_settings(client, superuser, home, settings):
    settings.WAGTAIL_AGENT = {"PROVIDER": "groq", "MODEL": "llama-x"}
    client.force_login(superuser)
    form = client.get(reverse("wagtail_agent_settings")).context["form"]
    assert form["provider"].value() == "groq"
    assert form["model"].value() == "llama-x"
    assert form.fields["provider"].disabled


@pytest.mark.django_db(transaction=True)
def test_answers_stream_under_asgi(async_client, script):
    """Under ASGI the stream must be asynchronous, or Django sends it only once it has ended."""
    import warnings

    from asgiref.sync import async_to_sync
    from asgiref.sync import sync_to_async
    from django.contrib.auth import get_user_model

    async def chat():
        user = await sync_to_async(get_user_model().objects.create_superuser)("asgi", "asgi@example.com", "pw")
        await sync_to_async(async_client.force_login)(user)
        response = await async_client.post(reverse("wagtail_agent_send"), {"message": "Hi"})
        return [chunk async for chunk in response.streaming_content]

    script[:] = [{"text": "Hello there."}]
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        chunks = async_to_sync(chat)()
    assert not [w for w in caught if "synchronous iterators" in str(w.message)]
    assert len(chunks) > 3  # sent piece by piece, not as one block
    assert b"Hello" in b"".join(chunks)


def test_budget_on_the_settings_page(client, superuser, home, settings):
    from wagtail_agent.models import AgentSettings

    client.force_login(superuser)
    settings.WAGTAIL_AGENT = {}
    data = {"save": "1", "enabled": "on", "provider": "anthropic", "daily_token_budget": "5000000", "model": ""}
    assert client.post(reverse("wagtail_agent_settings"), data).status_code == 302
    assert AgentSettings.load().daily_token_budget == 5_000_000

    settings.WAGTAIL_AGENT = {"DAILY_TOKEN_BUDGET": 1_000}
    form = client.get(reverse("wagtail_agent_settings")).context["form"]
    assert form.fields["daily_token_budget"].disabled
    assert form["daily_token_budget"].value() == 1_000


def test_a_wrong_api_address_is_explained(client, superuser, home, settings, monkeypatch):
    import io
    import urllib.request

    settings.WAGTAIL_AGENT = {}
    monkeypatch.setattr(urllib.request, "urlopen", lambda *args, **kwargs: io.BytesIO(b"<html>Welcome</html>"))
    client.force_login(superuser)
    models_url = reverse("wagtail_agent_models")
    data = {"provider": "custom", "api_key": "sk-x", "base_url": "https://example.com"}
    response = client.post(models_url, data)
    assert response.status_code == 200
    assert "OpenAI-compatible" in response.json()["error"]
    response = client.post(models_url, {**data, "base_url": "api.example.com/v1"})
    assert response.status_code == 200
    assert response.json()["error"]

    form = {"test": "1", "enabled": "on", "provider": "custom", "model": "m", **data}
    test = client.post(reverse("wagtail_agent_settings"), form).context["test"]
    assert test["ok"] is False
    assert test["error"] == "The AI provider ended the answer unexpectedly."


@pytest.mark.parametrize("provider", ["custom", "anthropic"])
def test_models_are_only_loaded_from_web_addresses(client, superuser, home, settings, tmp_path, provider):
    settings.WAGTAIL_AGENT = {}
    (tmp_path / "models").write_text('{"data": [{"id": "read-from-local-disk"}]}')
    client.force_login(superuser)
    data = {"provider": provider, "api_key": "sk-x", "base_url": f"file://{tmp_path}#"}
    response = client.post(reverse("wagtail_agent_models"), data)
    assert response.json() == {"models": [], "error": "The API address must start with http:// or https://."}
    form = {"enabled": "on", "provider": "custom", "model": "m", "base_url": "ftp://example.com/v1"}
    response = client.post(reverse("wagtail_agent_settings"), form)
    assert response.context["form"].errors["base_url"]


def test_the_saved_key_only_goes_to_the_saved_address(client, superuser, home, settings, monkeypatch):
    import io
    import urllib.request

    from wagtail_agent.models import AgentSettings

    sent = []

    def fake_urlopen(request, timeout=None):
        sent.append((request.full_url, request.get_header("Authorization")))
        return io.BytesIO(b'{"data": [{"id": "m1"}]}')

    settings.WAGTAIL_AGENT = {}
    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    AgentSettings.objects.update_or_create(
        pk=1, defaults={"provider": "openai", "api_key": "sk-SAVED", "model": "gpt", "enabled": True}
    )
    client.force_login(superuser)
    models_url = reverse("wagtail_agent_models")

    response = client.post(models_url, {"provider": "openai", "api_key": "", "base_url": "https://evil.example/v1"})
    assert response.json()["models"] == []
    assert "only sent to the saved API address" in response.json()["error"]
    form = {"test": "1", "enabled": "on", "provider": "openai", "model": "gpt", "base_url": "https://evil.example/v1"}
    test = client.post(reverse("wagtail_agent_settings"), form).context["test"]
    assert "only sent to the saved API address" in test["error"]
    monkeypatch.setenv("WAGTAIL_AGENT_API_KEY", "sk-ENV")
    client.post(models_url, {"provider": "openai", "api_key": "", "base_url": "https://evil.example/v1"})
    client.post(models_url, {"provider": "openai", "api_key": "sk-typed", "base_url": "https://evil.example/v1"})
    assert sent == []

    monkeypatch.delenv("WAGTAIL_AGENT_API_KEY")
    response = client.post(models_url, {"provider": "openai", "api_key": "", "base_url": ""})
    assert response.json()["models"] == [["m1", "m1"]]
    client.post(models_url, {"provider": "openai", "api_key": "sk-typed", "base_url": "https://other.example/v1"})
    assert sent == [
        ("https://api.openai.com/v1/models", "Bearer sk-SAVED"),
        ("https://other.example/v1/models", "Bearer sk-typed"),
    ]


def test_a_locked_key_is_never_shown_after_a_test(client, superuser, home, settings, monkeypatch, script):
    from wagtail_agent.models import AgentSettings

    settings.WAGTAIL_AGENT = {"PROVIDER": "scripted"}
    monkeypatch.setenv("WAGTAIL_AGENT_API_KEY", "sk-ENV-KEY-7777")
    AgentSettings.objects.update_or_create(pk=1, defaults={"api_key": "sk-ADMIN-ROW-KEY-5555", "enabled": True})
    script[:] = [{"text": "OK"}]
    client.force_login(superuser)
    response = client.post(reverse("wagtail_agent_settings"), {"test": "1", "enabled": "on", "api_key": ""})
    assert response.context["test"]["ok"] is True
    assert "ADMIN-ROW-KEY" not in response.content.decode()


def test_the_settings_page_names_the_key_in_use(client, superuser, home, settings, monkeypatch):
    from wagtail_agent.providers import load_config

    settings.WAGTAIL_AGENT = {"PROVIDER": "openai", "API_KEY": "settings-key"}
    client.force_login(superuser)
    assert client.get(reverse("wagtail_agent_settings")).context["key_from_env"] is False
    monkeypatch.setenv("WAGTAIL_AGENT_API_KEY", "env-key")
    assert load_config()["api_key"] == "env-key"
    response = client.get(reverse("wagtail_agent_settings"))
    assert response.context["key_from_env"] is True
    assert "WAGTAIL_AGENT_API_KEY</code> environment variable" in response.content.decode()


def test_send_refuses_an_id_that_is_not_a_number(client, editor, home):
    client.force_login(editor)
    response = client.post(reverse("wagtail_agent_send"), {"message": "hi", "conversation": "abc"})
    assert response.status_code == 404
    assert not Message.objects.exists()


@pytest.mark.parametrize("upload_id", ["99999999999999999999999", "-1", "x"])
def test_send_refuses_an_attachment_id_that_cannot_exist(client, editor, home, upload_id):
    client.force_login(editor)
    response = client.post(reverse("wagtail_agent_send"), {"message": "hi", "attachments": upload_id})
    assert response.status_code == 400
    assert not Message.objects.exists()


def test_an_unexpected_provider_error_ends_the_stream_and_keeps_the_text(client, editor, home, monkeypatch):
    from wagtail_agent.providers import scripted

    def broken(self, system, messages, tools):
        yield {"type": "text", "text": "Partial "}
        raise KeyError("choices")  # e.g. a malformed provider response

    monkeypatch.setattr(scripted.ScriptedClient, "stream", broken)
    client.force_login(editor)
    events = stream_events(client.post(reverse("wagtail_agent_send"), {"message": "hi"}))
    assert [e["type"] for e in events][-3:] == ["error", "done", "title"]
    saved = Message.objects.get(role="assistant")
    assert saved.content == "Partial "
    assert saved.error


def test_an_unexpected_error_in_a_turn_ends_the_stream_cleanly(client, editor, home, script, monkeypatch):
    from wagtail_agent.agent import loop

    def broken(*args, **kwargs):
        raise RuntimeError("a bug")

    monkeypatch.setattr(loop, "_record_usage", broken)
    script[:] = [{"text": "Hello."}]
    client.force_login(editor)
    events = stream_events(client.post(reverse("wagtail_agent_send"), {"message": "hi"}))
    assert [e["type"] for e in events][-3:] == ["error", "done", "title"]
    assert Message.objects.filter(role="assistant", content="Hello.").exists()
    assert Message.objects.filter(role="assistant").exclude(error="").exists()


@pytest.mark.parametrize(
    ("message", "tool"),
    [("hello there", "search_pages"), ("create users a@example.com b@example.com", "create_users")],
)
def test_the_demo_model_answers_ordinary_messages(db, message, tool):
    from dev.demo import fake_model

    events = list(fake_model.stream(None, None, [{"role": "user", "content": message}], []))
    assert [call["name"] for call in events[-1]["result"].tool_calls] == [tool]


MARKDOWN_CHECK = """
global.window = {location: {origin: "https://cms.example.org", href: "https://cms.example.org/admin/agent/"}};
require(process.argv[1]);
console.log(JSON.stringify(process.argv.slice(2).map(window.wagtailAgentMarkdown.render)));
"""


@pytest.mark.skipif(not shutil.which("node"), reason="needs node")
def test_markdown_links_stay_where_they_say():
    script = Path(__file__).parent.parent / "src" / "wagtail_agent" / "static" / "wagtail_agent" / "markdown.js"
    sources = [
        "[a](/\\evil.example/path)",
        "[a](https://cms.example.org.evil.com/)",
        "[a](/admin/pages/_x_/) and _this_",
        "[a](/admin/pages/3/)",
        "[a](https://cms.example.org/admin/)",
        "[a](https://example.com/)",
    ]
    output = subprocess.run(
        ["node", "-e", MARKDOWN_CHECK, str(script), *sources], capture_output=True, text=True, check=True
    ).stdout
    escaped, lookalike, emphasis, internal, same_site, external = json.loads(output)
    assert "<a" not in escaped
    assert 'target="_blank"' in lookalike
    assert 'href="/admin/pages/_x_/"' in emphasis
    assert "<em>this</em>" in emphasis
    assert internal == '<p><a href="/admin/pages/3/">a</a></p>'
    assert same_site == '<p><a href="https://cms.example.org/admin/">a</a></p>'
    assert 'target="_blank" rel="noopener noreferrer"' in external
