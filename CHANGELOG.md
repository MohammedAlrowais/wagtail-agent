# Changelog

## Unreleased

### Security

- Read tools show page drafts and history only to users who may edit or publish
  the page, list only the sites, images and documents the user can see, and
  look up `search_pages` parents among visible pages only.
- Permission checks now match the admin for submitting pages and snippets to
  moderation, linking documents in rich text, reusing uploads, adding people to
  groups (collection and workflow powers count), translating (locks, add and
  publish permission on every target) and publishing with a different mode
  than the card showed.
- The saved API key is only sent to the saved API address, API addresses must
  be http or https, and a key locked by settings is never shown.
- Chat links: backslash links are refused and look-alike hosts open in a new
  tab. A file sent in one conversation can't be attached in another.
- `[confirm: …]` markers are found in any case, spacing or entity form, and
  block publishing wherever they remain. Tool results stay data in
  conversation summaries, and reviewer comments are never editable child items.

### Fixed

- Pages: go-live and expiry dates, slugs of moves and copies, scheduled
  publishes, page references of the right type, and StreamField values are
  checked and stored as the admin does.
- Cards: a card can change the same item more than once; deletes are capped at
  50 and translations at 10 per card, and overlapping deletes are refused; a
  card is re-read under a lock before it is confirmed, answered or cancelled,
  and a confirm that lost the race answers 409.
- Bulk changes refuse content changed since the card, move child pages with
  their parent, publish snippets without a revision, skip items locked by
  others, and show where deleted items are used.
- Deletes say that aliases are kept and refuse pages above another site's home
  page.
- A translation that fails in every language fails the card instead of
  reporting success; a partial failure is named on the result.
- Search finds matches among the objects the user can see, however many
  others match.
- Uploads: files over the limit are reported, names are shortened with their
  extension kept, transparent images are shown on white, rolled-back cards
  delete the files they stored, and cleanup keeps files a waiting card uses.
- Redirects, groups, collections and users are validated as their admin forms
  validate them (blank names, loops, duplicate emails, siblings).
- Providers: lost connections, cut-off streams, parallel tool calls without an
  index and wrong API addresses give clear errors instead of failing; a turn
  that fails unexpectedly ends the stream with an error.
- Count strings use proper plural forms in English and Arabic.
- `wagtail-autotranslate` older than 0.3 no longer offers the translate tools.

### Added

- Answer a card's `[confirm: …]` questions on the card itself.
- Confirm clicked while a reply is streaming runs when the reply ends.
- `INCLUDE_MODELS`, `EXCLUDE_MODELS` and `MODEL_INSTRUCTIONS` settings: choose
  the page and snippet types the agent may use, and give it guidance per type.
- The `autotranslate` extra: `pip install "wagtail-agent[autotranslate]"`.
- Django 6.1 is declared and tested.

## 0.1.0 (2026-12-16)

The first release.

- The daily token budget can be set in Settings → AI agent, and tokens read
  from the provider's prompt cache count as a tenth.
- Previews in the chat work on sites that send `X-Frame-Options: DENY`.
- Answers stream under ASGI (uvicorn, daphne) too.
- User tools work with email-login user models that have a single `name` field.

Milestone M4: deleting, bulk changes, translation.

- Delete tools for pages (with their child pages), snippets, images,
  documents, empty collections, redirects, groups and users. Each card shows
  what goes and where it is used, from Wagtail's reference index, and suggests
  unpublishing or deactivating instead. It needs the number of items typed to
  confirm, the server checks that number too, and it is capped at 50 items.
- Bulk tools for pages (publish, unpublish, move, delete, tags, simple
  fields), snippets, images and documents, and users. The card freezes the
  exact item list, lists skipped items with the reason, and runs all-or-nothing
  (up to 200 items).
- `translate_page` and `translate_snippet` through wagtail-autotranslate, when
  it is installed.
- Docs: writing tools, security, testing. `dev/live_check.py` tries the agent
  against a real model on a copy of the demo database.

Milestone M3: snippets, media, users, groups, redirects.

- Files can be dropped into, pasted into or attached to the chat. They are
  checked with Wagtail's own image and document rules, kept per user, and
  deleted by `wagtail_agent_cleanup` once old.
- The model sees uploaded images (`SEND_IMAGES_TO_MODEL`), so it can write
  titles and alt text.
- `upload:N` lets one card add an image and use it on a page or snippet.
- Snippet tools: create, edit and publish. Snippets with drafts save a draft
  revision; publishing follows the admin, including workflows.
- Image, document and collection tools.
- `create_users` and `edit_user`. New users get an email with a link to choose
  their password; no password is ever set or shown. Only superusers may touch
  superusers, nobody can deactivate themselves, and if an invitation can't be
  sent the chat says so.
- `list_permissions`, `create_group` and `edit_group`, with a +/− diff on the
  card. Anyone who isn't a superuser can only grant permissions they hold
  themselves, including by adding people to a group.
- Redirect tools, when `wagtail.contrib.redirects` is installed.

Milestone M2: pages.

- Cards: changes the agent prepares and you confirm or cancel. Nothing is written before
  you confirm, and all changes of one request share one card. Asking for a change
  replaces the card. Confirming checks permissions again, refuses if someone else changed
  the page in the meantime, saves in one transaction, and lets the agent carry on.
- Page tools: create, edit, publish (now or scheduled), unpublish, move, copy, restore a
  revision, read a page's history. Publishing follows the admin exactly: it publishes if
  you have publish permission, and submits to the workflow if you don't.
- A live preview of the unsaved page on the card.
- StreamField, rich text, references, tags and inline items checked as the admin checks
  them, with exact error paths the agent can fix.
- Assumed values highlighted on the card. `[confirm: …]` markers block publishing.
- `ask_user`: questions with clickable answers.

Milestone M1: the foundation, read-only.

- The AI assistant chat in the admin, with streamed answers, saved private
  conversations and live tool progress.
- Providers: Anthropic (Claude), OpenAI, Google Gemini, Groq, OpenRouter and
  any OpenAI-compatible API, set in Settings → AI agent or in
  `settings.WAGTAIL_AGENT`.
- Read tools that act as the logged-in user: the site overview, page types and
  their fields, pages, snippets, images, documents, collections, users and
  groups.
- The `register_agent_tools` hook for a project's own tools.
- Reports → AI agent activity, a per-user daily token budget, a cap on tool
  calls per message, and automatic summaries of long conversations.
- English and Arabic, right-to-left.
