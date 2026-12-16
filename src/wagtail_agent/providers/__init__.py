from .. import conf
from .base import PROVIDERS
from .base import NotConfigured
from .base import ProviderError
from .base import TurnResult
from .base import check_config
from .base import load_config

__all__ = ["PROVIDERS", "NotConfigured", "ProviderError", "TurnResult", "get_client", "list_models", "load_config"]


def get_client(config=None):
    """A client for the configured provider; raises NotConfigured with the reason."""
    config = dict(config or load_config())
    config.setdefault("effort", conf.get("EFFORT"))
    provider = check_config(config)
    if provider.api == "anthropic":
        from .claude import ClaudeClient  # noqa: PLC0415

        return ClaudeClient(config)
    if provider.api == "scripted":
        from .scripted import ScriptedClient  # noqa: PLC0415

        return ScriptedClient(config)
    from .chat import ChatClient  # noqa: PLC0415

    return ChatClient(config)


def list_models(config):
    """``(models, error)`` for the admin's Model dropdown."""
    if not config["api_key"] and config["provider"] not in ("openrouter", "anthropic"):
        return [], ""
    try:
        return get_client({**config, "enabled": True, "model": config["model"] or "-"}).list_models(), ""
    except ProviderError as exc:
        return [], str(exc)
