# wagtail-agent

An AI assistant inside the Wagtail admin. Ask in plain language, and the agent
finds pages, reads their content, explains your page types and checks who can
do what. It works with Claude, GPT, Gemini, Groq, OpenRouter or any
OpenAI-compatible API.

> **Status: 0.1.0, the first release.** Tested on Python 3.11 to 3.14,
> Wagtail 6.3 to 8 and Django 4.2 to 6.1. Feedback is welcome.

## What it does

You ask in plain language. The agent looks things up as you, prepares the
change, and shows it on a **card**: every field, the values it assumed, a
preview, and warnings. **Nothing is saved until you click Confirm.**


- **Pages, behind a confirm card:** "add a news item about the book fair on
  Thursday" produces a card. It lists every field, highlights the values the agent
  assumed, and shows a live preview of the unsaved page. Nothing is saved until you
  click Confirm, and the save is made as you, with your permissions. "Publish it"
  publishes, or submits to the page's moderation workflow if you can't publish.

- **AI assistant** in the admin menu: a full-page chat that streams answers
  and shows each tool as it runs. Conversations are saved and private to each
  user.
- **Snippets, images and documents:** drag files into the chat (or paste or
  attach them). A single card can add a photo to the library and use it on a
  page or snippet. The agent sees uploaded images, so it can write their titles
  and alt text.
- **Users, groups and permissions:** "create 3 editors for the culture section"
  produces one card. New users get an email with a link to choose their own
  password; no password ever passes through the chat. People who aren't
  superusers can only grant permissions they hold themselves.
- **Redirects and collections**, when `wagtail.contrib.redirects` is installed.
- **Deleting, with safeguards:** the card shows everything that goes, including
  child pages, and where each item is used. It suggests unpublishing or
  deactivating when that would do. You must type the number of items to
  confirm. Up to 50 per card.
- **Bulk changes:** "unpublish all news from before 2024", "move these images to
  Events", "deactivate users who haven't logged in this year". The card lists
  exactly which items change and which are skipped, and why. Up to 200 per card.
- **Translation** through [wagtail-autotranslate](https://github.com/MohammedAlrowais/wagtail-autotranslate)
  0.3 or newer, when it is installed (`pip install "wagtail-agent[autotranslate]"`): "translate the book fair
  news into English".
- **Tools** that act as the logged-in user and show only what that user can
  see in the admin:
  - the site overview
  - page types and their fields, StreamField blocks included
  - search and read pages
  - snippets
  - images and documents
  - collections
  - users and groups, with their permissions
- **Settings → AI agent** (superusers): choose the provider and model, paste
  the key, test the connection, and write site instructions that are added to
  every conversation.
- **Reports → AI agent activity** (superusers): every tool the agent ran, for
  whom, with what result.
- **Limits:** a daily token budget per user, set in Settings → AI agent
  (tokens read from the provider's cache count as a tenth), and a cap on tool
  calls per message.
- **Translations:** English and Arabic, with full right-to-left support.

## Install

```bash
pip install wagtail-agent
```

```python
INSTALLED_APPS = [
    "wagtail_agent",
    # ...
]
```

```bash
python manage.py migrate
```

Then open **Settings → AI agent**, choose a provider, paste an API key, test
the connection and save. To let a group use the assistant, give it the **"Can
use the AI agent"** permission in Settings → Groups. Superusers can always use
it.

## Settings

Everything is optional. A value set here takes priority over the admin and is
locked there.

```python
WAGTAIL_AGENT = {
    "PROVIDER": "anthropic",        # anthropic, openai, gemini, groq, openrouter, custom
    "API_KEY": "...",               # or the WAGTAIL_AGENT_API_KEY environment variable, which wins
    "MODEL": "claude-opus-5-5",
    "BASE_URL": "",                 # "custom" only: an OpenAI-compatible API
    "INSTRUCTIONS": "",             # house style, added to every conversation
    "EFFORT": "",                   # Claude: low / medium / high / xhigh / max
    "MAX_TOKENS": 32000,            # longest reply of one model call
    "TIMEOUT": 300,                 # seconds
    "MAX_TOOL_CALLS": 15,           # per message
    "DAILY_TOKEN_BUDGET": 2_000_000,  # per user per day; 0 for no limit (also in Settings → AI agent)
    "SUMMARIZE_AFTER_CHARS": 120_000,  # long chats are summarised past this
    "MAX_TOOL_RESULT_CHARS": 30_000,
    "SEND_IMAGES_TO_MODEL": True,   # show dropped images to the model (resized to 1024px)
    "MAX_UPLOAD_SIZE": 20 * 1024 * 1024,
    "UPLOAD_COLLECTION": "AI uploads",  # default collection for new images and documents
    "MAX_USERS_PER_CARD": 20,
    "INCLUDE_MODELS": [],           # page and snippet types the agent may use; empty for all
    "EXCLUDE_MODELS": [],           # page and snippet types it may never use
    "MODEL_INSTRUCTIONS": {},       # {"news.NewsPage": "..."}: guidance for one type
}
```

Pick a model that can call tools. With Claude and no key set, the `anthropic`
SDK also accepts `ANTHROPIC_API_KEY`.

### Choosing the page and snippet types the agent uses

```python
WAGTAIL_AGENT = {
    "EXCLUDE_MODELS": ["base.FormPage", "base.FooterText"],
    "MODEL_INSTRUCTIONS": {
        "news.NewsPage": "Keep the intro under 40 words and always set a listing image.",
    },
}
```

Types are given as `"app.Model"` labels (case doesn't matter). With
`INCLUDE_MODELS` set, the agent uses only the types listed there, so include the
parent page types it should add pages under. A type in `EXCLUDE_MODELS` is left
out even if it is included. The agent can't find, read, create, change, publish,
delete or translate pages and snippets of a left-out type, and it refuses to
delete, copy or unpublish a page together with child pages of such a type.
Images, documents, users and groups are not affected.

`MODEL_INSTRUCTIONS` are shown to the agent with the type's fields whenever it
looks the type up, which it does before writing content of that type.

### Uploads and email

Files dropped into the chat are kept until a card uses them. To delete old ones
(those a card waiting for confirmation uses are kept), run this command daily
(with cron, for example):

```bash
python manage.py wagtail_agent_cleanup
```

Invitations for new users go out with Django's email settings (`MAILERS` on
Django 6.1+, `EMAIL_BACKEND` before that), using Wagtail's password-reset link.
If password reset is turned off (`WAGTAIL_PASSWORD_RESET_ENABLED = False`), no
invitation is sent and the card says so.

### Streaming behind a proxy

Answers stream as server-sent events, so each message keeps one worker busy
until the answer is done (usually 5–60 seconds). Turn off response buffering
for `/admin/agent/send/`. nginx honours the `X-Accel-Buffering: no` header the
view sends. If a proxy still buffers, the chat shows the whole answer when it
ends.

## Documentation

- [Writing your own tools](https://github.com/MohammedAlrowais/wagtail-agent/blob/master/docs/writing-tools.md): read tools, write tools with
  cards, and the rules they follow
- [How the agent stays inside the user's permissions](https://github.com/MohammedAlrowais/wagtail-agent/blob/master/docs/security.md), and what
  is sent to the AI provider
- [Testing with the scripted provider](https://github.com/MohammedAlrowais/wagtail-agent/blob/master/docs/testing.md)
- [Design decisions](https://github.com/MohammedAlrowais/wagtail-agent/blob/master/DESIGN.md)

## Development

```bash
uv venv && uv pip install -e ".[test]"
.venv/bin/python -m pytest
```

To try it by hand, see [dev/README.md](https://github.com/MohammedAlrowais/wagtail-agent/blob/master/dev/README.md). To check it against the
real model chosen in the demo's Settings → AI agent, on a throwaway copy of the
demo database:

```bash
.venv/bin/python dev/live_check.py
```
