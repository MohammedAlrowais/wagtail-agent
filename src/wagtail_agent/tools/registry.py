from wagtail import hooks

from .base import Tool

HOOK = "register_agent_tools"


def all_tools():
    """Every registered tool, by name. A later hook replaces an earlier tool of the same name."""
    tools = {}
    for hook in hooks.get_hooks(HOOK):
        for item in hook() or ():
            tool = item() if isinstance(item, type) else item
            if not isinstance(tool, Tool) or not tool.name:
                msg = f"{HOOK} returned {item!r}, which is not a named Tool"
                raise TypeError(msg)
            tools[tool.name] = tool
    return tools


def available_tools(context):
    """The tools this user may use, by name."""
    return {name: tool for name, tool in all_tools().items() if tool.is_available(context)}
