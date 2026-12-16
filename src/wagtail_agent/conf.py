"""Settings for wagtail-agent, read from ``settings.WAGTAIL_AGENT``.

Every key is optional. Provider, key, model, address and site instructions are
normally set in the admin (Settings -> AI agent); a value given here takes
priority over the admin's and locks that field there.

    WAGTAIL_AGENT = {
        "PROVIDER": "anthropic",   # anthropic, openai, gemini, groq, openrouter, custom
        "API_KEY": "...",          # or the WAGTAIL_AGENT_API_KEY environment variable, which wins
        "MODEL": "claude-opus-5-5",
        "BASE_URL": "",            # "custom" only: an OpenAI-compatible API
        "INSTRUCTIONS": "",        # house style, added to every conversation
    }
"""

import os

from django.conf import settings

API_KEY_ENV = "WAGTAIL_AGENT_API_KEY"

DEFAULTS = {
    "PROVIDER": "",
    "API_KEY": "",
    "MODEL": "",
    "BASE_URL": "",
    "INSTRUCTIONS": "",
    # Claude only: low / medium / high / xhigh / max. Empty: the model's default.
    "EFFORT": "",
    # Longest reply of one model call, in tokens.
    "MAX_TOKENS": 32000,
    # Seconds before a model request gives up.
    "TIMEOUT": 300,
    # Most tool calls the agent may make while answering one message.
    "MAX_TOOL_CALLS": 15,
    # Tokens one user may spend per day (cached input tokens count as CACHED_TOKEN_WEIGHT);
    # 0 for no limit. Also set in the admin (Settings -> AI agent); a value here wins.
    "DAILY_TOKEN_BUDGET": 2_000_000,
    # Older turns are summarised once the conversation passes this many characters.
    "SUMMARIZE_AFTER_CHARS": 120_000,
    # Characters of one tool result sent to the model; longer results are cut.
    "MAX_TOOL_RESULT_CHARS": 30_000,
    # Show images dropped into the chat to the model (resized), so it can describe them.
    "SEND_IMAGES_TO_MODEL": True,
    # Largest file that can be dropped into the chat, in bytes (images also obey
    # WAGTAILIMAGES_MAX_UPLOAD_SIZE).
    "MAX_UPLOAD_SIZE": 20 * 1024 * 1024,
    # The collection uploads go to when the user names none; created when first needed.
    "UPLOAD_COLLECTION": "AI uploads",
    # Most users one card may create.
    "MAX_USERS_PER_CARD": 20,
    # Page and snippet types the agent may use, as "app.Model" labels; empty for all of them.
    "INCLUDE_MODELS": [],
    # Page and snippet types the agent may never see or change, even if included.
    "EXCLUDE_MODELS": [],
    # Instructions for one page or snippet type, shown with its fields: {"news.NewsPage": "..."}.
    "MODEL_INSTRUCTIONS": {},
}


def get(key):
    user = getattr(settings, "WAGTAIL_AGENT", {}) or {}
    return user.get(key, DEFAULTS[key])


def user_options():
    return dict(getattr(settings, "WAGTAIL_AGENT", {}) or {})


def env(name, default=None):
    return os.environ.get(name, default)


# A token read from the provider's prompt cache costs 5-10% of a normal input token.
CACHED_TOKEN_WEIGHT = 0.1


def daily_budget():
    """Tokens one user may use per day; 0 for no limit. Django settings, then the admin, then 2,000,000."""
    options = user_options()
    if "DAILY_TOKEN_BUDGET" in options:
        return int(options["DAILY_TOKEN_BUDGET"] or 0)
    from .models import AgentSettings  # noqa: PLC0415 - models load after apps

    stored = AgentSettings.load().daily_token_budget
    return DEFAULTS["DAILY_TOKEN_BUDGET"] if stored is None else int(stored)
