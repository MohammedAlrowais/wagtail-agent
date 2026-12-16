"""A fake model for the demo, so the chat can be tried without an API key.

- "add news about X"  -> a create_page card for a news page about X
- "publish" (after a card was confirmed) -> a publish_page card
- an attached image                -> a card adding it, and a team member (snippet) using it as photo
- "create users a@x.com b@y.com"   -> a create_users card in the "News editors" group
- "delete <page title>"            -> a delete_page card
- anything else        -> searches pages for the last word and lists them
"""

import json
import re
from datetime import date

from tests.testapp.models import NewsIndexPage
from wagtail_agent.providers import TurnResult
from wagtail_agent.providers.scripted import ScriptedClient


def _text(text, tool_calls=(), messages=()):
    chunks = [text[i : i + 12] for i in range(0, len(text), 12)]
    for chunk in chunks:
        yield {"type": "text", "text": chunk}
    calls = [{"id": f"demo-{len(messages)}-{i}", **call} for i, call in enumerate(tool_calls)]
    yield {
        "type": "done",
        "result": TurnResult(
            text=text,
            tool_calls=calls,
            stop_reason="tool_use" if calls else "end",
            input_tokens=1500,
            output_tokens=80,
            model="scripted",
        ),
    }


def stream(self, system, messages, tools):
    last = messages[-1]
    content = last.get("content") or ""

    if last["role"] == "user" and content.startswith("[Event"):
        if "confirmed" in content and "Done" in content:
            yield from _text("Done: it is saved as a **draft**. Say **publish** when you want it live.")
        else:
            yield from _text("No problem: nothing was changed. What should I change?")
        return

    if last["role"] == "user":
        uploads = re.findall(r"upload:(\d+) \(image “([^”]+)”", content)
        if uploads:
            upload_id, name = uploads[0]
            person = name.rsplit(".", 1)[0].replace("-", " ").replace("_", " ").title()
            ref = f"upload:{upload_id}"
            calls = [
                {
                    "name": "create_image",
                    "arguments": {"upload": ref, "title": person, "description": f"Portrait of {person}"},
                },
                {
                    "name": "create_snippet",
                    "arguments": {
                        "model": "testapp.Person",
                        "fields": {"name": person, "role": "[confirm: their role]", "photo": ref},
                        "assumed_fields": ["name"],
                    },
                },
            ]
            yield from _text(f"I'll add the photo and a team member called **{person}**.", calls, messages)
            return
        deleting = re.search(r"\bdelete\b\s+(?:the\s+)?(?:page\s+)?(.+)", content, re.IGNORECASE)
        if deleting:
            from wagtail.models import Page

            page = Page.objects.filter(title__icontains=deleting.group(1).strip().rstrip(".?!"), depth__gt=2).first()
            if page:
                call = {"name": "delete_page", "arguments": {"page_id": page.pk}}
                yield from _text(f"Here is what deleting **{page.title}** would remove.", [call], messages)
                return
                emails = re.findall(r"[\w.+-]+@[\w-]+\.[\w.]+", content)
        if emails and re.search(r"\b(create|add)\b.*\busers?\b", content, re.IGNORECASE):
            call = {
                "name": "create_users",
                "arguments": {"users": [{"email": e, "groups": ["News editors"]} for e in emails]},
            }
            yield from _text("I'll create the accounts in the News editors group.", [call], messages)
            return
        match = re.search(r"\b(?:add|create)\b.*?\babout\b\s+(.+)", content, re.IGNORECASE)
        if match:
            subject = match.group(1).strip().rstrip(".?!")
            index = NewsIndexPage.objects.first()
            fields = {
                "title": subject[:1].upper() + subject[1:],
                "date": date.today().isoformat(),
                "intro": f"News about {subject}.",
                "body": f"<p>Everything about {subject}: dates, place and programme. [confirm: the opening hours]</p>",
                "content": [
                    {"type": "heading", "value": "Programme"},
                    {"type": "card", "value": {"heading": "Opening", "text": "<p>Welcome and <b>talks</b>.</p>"}},
                ],
            }
            call = {
                "name": "create_page",
                "arguments": {
                    "page_type": "testapp.NewsPage",
                    "parent_id": index.pk if index else None,
                    "fields": fields,
                    "assumed_fields": ["date", "intro"],
                },
            }
            yield from _text("I'll prepare a news page.", [call], messages)
            return
        if "publish" in content.lower():
            ids = [int(m) for m in re.findall(r"\(id (\d+)", " ".join(m.get("content") or "" for m in messages))]
            if ids:
                call = {"name": "publish_page", "arguments": {"page_id": ids[-1]}}
                yield from _text("Here is the publishing card.", [call], messages)
                return
        words = [w for w in content.replace("?", " ").split() if len(w) > 3]
        query = words[-1] if words else ""
        text = f"Let me search the pages for **{query}**." if query else "Let me list the latest pages."
        call = {"name": "search_pages", "arguments": {"query": query} if query else {}}
        yield from _text(text, [call], messages)
        return

    # A tool result.
    if last.get("name") in (
        "create_page",
        "publish_page",
        "edit_page",
        "create_image",
        "create_snippet",
        "create_users",
        "delete_page",
    ):
        if last.get("is_error"):
            yield from _text(f"That didn't work:\n\n{content}")
        else:
            yield from _text(
                "Here is the card. The **date** and **intro** are my assumptions, and the text has a "
                "point marked to confirm. Open the preview, then confirm or cancel."
            )
        return
    data = json.loads(content).get("data", {}) if not last.get("is_error") else {}
    pages = data.get("pages", [])
    if not pages:
        yield from _text("I found no pages for that.")
        return
    rows = "\n".join(f"| [{p['title']}]({p['edit_url']}) | {'live' if p['live'] else 'draft'} |" for p in pages)
    yield from _text(f"I found {data['total']} pages:\n\n| Page | Status |\n|---|---|\n{rows}")


def install():
    ScriptedClient.stream = stream
