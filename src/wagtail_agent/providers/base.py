"""What every provider client shares: the provider list, settings and the turn format.

A conversation is kept in a provider-neutral form, a list of dicts:

    {"role": "user", "content": "text"}
    {"role": "assistant", "content": "text", "tool_calls": [{"id", "name", "arguments"}],
     "raw": <provider content>, "provider": "...", "model": "..."}
    {"role": "tool", "tool_call_id": "...", "name": "...", "content": "text", "is_error": False}

Tools are ``{"name", "description", "input_schema"}`` with a JSON schema.

A client's ``stream(system, messages, tools)`` yields ``{"type": "text", "text": ...}``
while the model writes, then one ``{"type": "done", "result": TurnResult}``.
"""

import json
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from dataclasses import field

from django.utils.translation import gettext as _

from .. import conf

USER_AGENT = "wagtail-agent"


class ProviderError(Exception):
    """The model could not be reached or gave an unusable answer; shown to the user."""

    usage = None  # a TurnResult with the tokens spent before it failed, if any


class NotConfigured(ProviderError):
    """The agent is not set up: no provider, key or model."""


@dataclass(frozen=True)
class Provider:
    label: str
    api: str  # "anthropic" (Messages API), "openai" (chat completions) or "scripted" (tests)
    base_url: str
    default_model: str
    key_url: str = ""
    models: tuple = ()  # (id, label) offered in the admin's Model dropdown


CLAUDE_MODELS = (
    ("claude-opus-5-5", "Claude Opus 5.5 - best for most sites ($4 / $20 per million tokens in / out)"),
    ("claude-sonnet-5-5", "Claude Sonnet 5.5 - balanced ($2 / $10)"),
    ("claude-haiku-5-5", "Claude Haiku 5.5 - fastest and cheapest ($0.10 / $0.50)"),
    ("claude-fable-5-2", "Claude Fable 5.2 - most capable, most expensive ($8 / $40)"),
)

# Suggested models are only a starting point: the admin loads the models the
# key can use from the provider, and any model id can be typed in. The agent
# needs a model that can call tools.
PROVIDERS = {
    "anthropic": Provider("Anthropic (Claude)", "anthropic", "", "claude-opus-5-5",
                          "https://platform.claude.com/settings/keys", CLAUDE_MODELS),
    "openai": Provider("OpenAI (GPT)", "openai", "https://api.openai.com/v1", "gpt-6.2-sol",
                       "https://platform.openai.com/api-keys"),
    "gemini": Provider("Google Gemini", "openai", "https://generativelanguage.googleapis.com/v1beta/openai",
                       "gemini-3.8-flash", "https://aistudio.google.com/apikey"),
    "groq": Provider("Groq", "openai", "https://api.groq.com/openai/v1", "openai/gpt-oss-120b",
                     "https://console.groq.com/keys"),
    "openrouter": Provider("OpenRouter", "openai", "https://openrouter.ai/api/v1",
                           "anthropic/claude-sonnet-5-5", "https://openrouter.ai/settings/keys"),
    "custom": Provider("Other (OpenAI-compatible API)", "openai", "", ""),
    # Replays a fixed list of turns; for tests and demos, set in settings only.
    "scripted": Provider("Scripted (tests)", "scripted", "", "scripted"),
}  # fmt: skip

OPTION_FIELDS = {
    "PROVIDER": "provider",
    "API_KEY": "api_key",
    "MODEL": "model",
    "BASE_URL": "base_url",
    "INSTRUCTIONS": "instructions",
}


@dataclass
class TurnResult:
    text: str = ""
    tool_calls: list = field(default_factory=list)  # [{"id", "name", "arguments"}]
    # "end", "tool_use", "max_tokens", "refusal", "filtered"
    stop_reason: str = "end"
    input_tokens: int = 0  # all input tokens, cached ones included
    output_tokens: int = 0
    cached_tokens: int = 0  # input tokens read from the provider's prompt cache (much cheaper)
    raw: object = None
    model: str = ""


def load_config(options=None, stored=None):
    """The settings the agent runs with: the admin's, overridden by Django settings.

    Returns a dict with provider, api_key, model, base_url, instructions,
    enabled, and ``fixed``: the fields set in Django settings or the environment.
    """
    from ..models import AgentSettings  # noqa: PLC0415 - models load after apps

    options = conf.user_options() if options is None else options
    stored = AgentSettings.load() if stored is None else stored
    config = {name: getattr(stored, name) or "" for name in OPTION_FIELDS.values()}
    config["enabled"] = stored.enabled
    fixed = set()
    for option, name in OPTION_FIELDS.items():
        if options.get(option):
            config[name] = options[option]
            fixed.add(name)
    env_key = conf.env(conf.API_KEY_ENV)
    if env_key:
        config["api_key"] = env_key
        fixed.add("api_key")
    if "provider" in fixed and ({"api_key"} <= fixed or config["provider"] == "scripted"):
        config["enabled"] = True  # fully set up in settings: the admin switch doesn't apply
    provider = PROVIDERS.get(config["provider"]) or PROVIDERS["anthropic"]
    config["model"] = config["model"] or provider.default_model
    config["base_url"] = (config["base_url"] or provider.base_url).rstrip("/")
    config["fixed"] = fixed
    return config


def check_config(config):
    """Raise NotConfigured with a reason an admin can act on, or return the Provider."""
    if not config["enabled"]:
        raise NotConfigured(_("The AI agent is switched off in Settings → AI agent."))
    provider = PROVIDERS.get(config["provider"])
    if provider is None:
        msg = _("Unknown AI provider %(name)r.") % {"name": config["provider"]}
        raise NotConfigured(msg)
    # Claude can also find a key on its own (ANTHROPIC_API_KEY, `ant auth login`).
    if not config["api_key"] and provider.api == "openai":
        raise NotConfigured(_("No API key is set: add one in Settings → AI agent."))
    if not config["model"]:
        raise NotConfigured(_("No model is chosen in Settings → AI agent."))
    if provider.api == "openai" and not config["base_url"]:
        raise NotConfigured(_("No API address is set for this provider."))
    if config["base_url"] and urllib.parse.urlsplit(config["base_url"]).scheme.lower() not in ("http", "https"):
        raise NotConfigured(_("The API address must start with http:// or https://."))
    return provider


class BaseClient:
    def __init__(self, config):
        self.config = config
        self.timeout = float(conf.get("TIMEOUT"))
        self.max_tokens = int(conf.get("MAX_TOKENS"))

    @property
    def label(self):
        return f"{self.config['provider']}/{self.config['model']}"

    def stream(self, system, messages, tools):
        raise NotImplementedError

    def complete(self, system, prompt):
        """A plain answer to one prompt, without tools (used for summaries)."""
        result = None
        for event in self.stream(system, [{"role": "user", "content": prompt}], []):
            if event["type"] == "done":
                result = event["result"]
        return result

    def list_models(self):
        return []

    # --- HTTP, without extra dependencies ---------------------------------------

    def request(self, url, payload=None, headers=None, method="POST"):
        body = None if payload is None else json.dumps(payload).encode("utf-8")
        headers = {"User-Agent": USER_AGENT, **(headers or {})}
        if body is not None:
            headers["Content-Type"] = "application/json; charset=UTF-8"
        try:
            request = urllib.request.Request(url, data=body, headers=headers, method=method)  # noqa: S310
            return urllib.request.urlopen(request, timeout=self.timeout)  # noqa: S310 - URLs from settings
        except urllib.error.HTTPError as exc:
            text = exc.read().decode("utf-8", "replace")
            msg = f"HTTP {exc.code}: {error_message(text)}"
            raise ProviderError(msg) from exc
        except (urllib.error.URLError, TimeoutError, ValueError) as exc:
            msg = _("Could not reach the AI provider (%(error)s).") % {"error": exc}
            raise ProviderError(msg) from exc


def error_message(body):
    """The readable message of an API error body, e.g. {"error": {"message": "..."}}."""
    try:
        data = json.loads(body)
    except ValueError:
        return body[:500]
    if isinstance(data, list) and data:
        data = data[0]
    error = data.get("error", data) if isinstance(data, dict) else data
    if isinstance(error, dict):
        return str(error.get("message") or error)[:500]
    return str(error)[:500]
