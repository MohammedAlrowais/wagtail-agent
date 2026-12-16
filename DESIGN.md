# wagtail-agent: design

Agreed on 2026-12-13, before building started. Milestones M1–M4 build towards it;
see "Milestones" at the end for what each one adds.

## What it is

An AI assistant inside the Wagtail admin. An editor writes in plain language
("add a news item about the book fair", "create 3 users and give them publish
rights on News"). The agent looks things up, prepares the change, shows a
preview, and changes nothing until the editor confirms. It is a reusable
package (`wagtail-agent`, app `wagtail_agent`) for any Wagtail 6.3+ project.

## Decisions

### Foundations
- **Providers:** one pattern copied from wagtail-autotranslate: a `PROVIDERS`
  registry (anthropic, openai, gemini, groq, openrouter, custom). Settings come
  from the admin's settings row, then `settings.WAGTAIL_AGENT`, then the
  `WAGTAIL_AGENT_API_KEY` environment variable, each overriding the one before.
  A field set in settings or the environment is locked in the admin. The model dropdown loads live from the provider.
- **Two clients, one interface:** `ClaudeClient` uses the `anthropic` SDK with
  native tool use. `ChatClient` uses the OpenAI-style tool calls that OpenAI,
  Gemini, Groq, OpenRouter and custom endpoints share. A `scripted` client
  serves tests and demos.
- **Tools only:** the agent works only through tools defined in Python. It
  never runs code that the model writes.
- **Acts as the logged-in user:** every tool checks Wagtail's own permission
  policies, both when it proposes a change and again when it runs. The agent
  can never do more than the user could do by hand.
- **Reads run, writes wait:** read tools run straight away. Every write
  (create, edit, publish, delete, permissions) becomes a proposal card, and
  nothing is written until the user confirms. A batch is confirmed once and
  runs in one transaction.
- **Coverage:** pages, snippets, users, groups and permissions, images and
  documents, redirects, collections, and bulk actions.
- **Model introspection:** fields come from each model's admin edit form
  (panels and inline panels), including StreamField blocks and rich-text
  features. Projects can include or exclude models and add instructions per
  model (`INCLUDE_MODELS`, `EXCLUDE_MODELS`, `MODEL_INSTRUCTIONS`).
- **Publishing:** saving creates a draft revision. "Publish it" is an action
  like any other, behind a confirm card. It does exactly what the admin would
  do for this user: it publishes if they have publish permission, and submits
  to the workflow otherwise.
- **Versions:** Wagtail 6.3 LTS to 8, Django 4.2+, Python 3.11+.
- **Languages:** the chat UI is translated (Arabic first) and works
  right-to-left. Pages are created in a chosen locale. Linked translations come
  in v2, through the wagtail-autotranslate integration.
- **History and audit:** conversations are saved per user and private to that
  user. Every tool run is logged in `AuditEntry` (Reports → AI agent activity,
  superusers only). Confirmed changes also write Wagtail's own log entries.

### Inside the agent
- **Where it runs:** the agent runs inside the streaming request, with no
  Celery and no extra infrastructure. If the page is closed, the partial turn
  stays saved and the next turn repairs it.
- **Proposals:** a `Proposal` row holds `[{"tool", "arguments"}]`. On confirm,
  the agent checks permissions again, validates, runs in `transaction.atomic`,
  writes audit and log entries, and sends the result back to the model so it
  can continue ("Saved as draft. Publish it?").
- **StreamField and rich text:** each block becomes a JSON schema. Output is
  checked with the block's `to_python` and `clean`, and errors go back to the
  model (up to 2 retries). Rich-text HTML is cleaned down to the field's
  enabled features and converted to Wagtail's storage format.
- **Missing information:** required fields get sensible defaults, highlighted
  on the card as assumed. The agent asks only when it can't reasonably guess.
  It never invents facts: anything unsure is marked `[confirm: …]`.
- **Where new pages go:** the parent comes from page-type rules. With exactly
  one valid parent the agent uses it; with several, or several sites, it asks
  with clickable choices.
- **Editing:** an edit creates a new draft revision and touches only the fields
  asked for. The agent respects page locks and warns about someone else's
  unpublished changes.
- **House style:** site instructions from the settings row are added to every
  conversation. Long chats are summarised automatically.
- **Prompt injection:** tool results are passed to the model as data, never as
  instructions. Because every write needs a confirm card, injected text can at
  worst produce a card the user rejects.
- **Extension:** projects add tools with the `register_agent_tools` hook. Each
  tool declares its argument schema, whether it reads or writes, its
  permission check and its preview. The built-in tools are registered the same
  way.
- **Scheduling:** "publish on Friday" sets `go_live_at`. The card warns that
  this needs the `publish_scheduled` cron job.
- **Tests:** use the scripted provider, with no API calls.

### Chat and limits
- **Where the chat lives:** one full-page chat under "AI assistant" in the
  main menu. A slide-out panel on every admin screen comes in v2.
- **Streaming:** server-sent events over a POST `fetch`, read by a Stimulus
  controller. At the end of a turn the conversation is reloaded from the
  server, so buffering proxies still show the saved result.
- **Access and limits:** the `wagtail_agent.use_agent` permission controls who
  can use the chat. Each user has a daily token budget
  (`DAILY_TOKEN_BUDGET`), and each message allows at most `MAX_TOOL_CALLS`
  tool calls.
- **New users:** get Wagtail's "set your password" email. No password is ever
  shown in the chat or stored in its history.
- **Uploads:** files are dragged into the chat and go to an "AI uploads"
  collection unless the user names another one. The user's add permission on
  that collection is required. The agent never downloads from a URL.
- **Deletes:** the card shows the full impact (child pages, and where the item
  is used, from the reference index). It suggests unpublishing when that would
  do. Confirming needs a separate red button and typing the count. A bulk
  delete is capped at 50 items.
- **Autotranslate:** if `wagtail_autotranslate` is installed, the agent gets a
  `translate_page` tool.

## Choices made while building M2

- **One generic tool per action, not one schema per page type:** `create_page` and `edit_page`
  take `fields` as a free object. `describe_model` documents the exact format, and the
  server validates with precise paths (`fields.content[0].card.heading: …`). This keeps
  the tool list small and cacheable on sites with many page types.
- **`[confirm: …]` markers:** a page that contains one can be saved as a draft but not
  published.
- **Rich text:** the model's HTML is made well-formed, then put through the same
  contentstate round trip as Draftail, so only the field's features survive. Links are
  written `href="page:ID"` / `href="document:ID"`.
- **Preview:** the unsaved page is placed in the tree as Wagtail's own preview does and
  rendered with `make_preview_request`, inside a transaction that is rolled back.

## Choices made while building M3

- **Granting permissions:** anyone who isn't a superuser may grant only the
  permissions they hold themselves, on pages, collections and models. This also
  covers adding a user to a group. It is stricter than Wagtail's group editor, on
  purpose.
- **Uploaded images are sent to the model,** resized to at most 1024px, so it
  can describe them. `SEND_IMAGES_TO_MODEL = False` turns this off.
- **`upload:N` stands for a file dropped in the chat.** While preparing a card
  or previewing it, a temporary object is made from the upload inside a
  transaction that is rolled back. When the card is applied, the
  `create_image` / `create_document` action of the same card runs first and
  the rest of the card uses what it made.
- **Invitations** use Wagtail's password-reset link with the library's own
  invitation text. They are sent after the transaction commits. A failure is
  reported in the chat; it never undoes the new account.

## Choices made while building M4

- **Translations run inside the confirm request,** with no Celery needed; at
  most 10 per card. Queuing them through autotranslate's background mode is a
  later option.
- **User deletion is allowed,** but every card suggests deactivating instead,
  and the tool's description tells the model to prefer deactivation.
- **Bulk cards freeze their item list** when they are made. Confirming refuses
  if any item has changed or can no longer be changed, rather than acting on a
  different set of items.
- **A page can only be translated once its parent page has a version in the
  target language,** as autotranslate requires. The card says so before
  anything runs.

## Milestones

1. **M1 (done):** providers, the settings page, the chat with streaming, the
   agent loop, read-only tools, the activity report, the Arabic locale, tests
   and CI.
2. **M2 (done):** pages: create and edit drafts, previews of the unsaved page,
   publishing and workflows, StreamField and rich text, choosing the parent
   page, proposal cards.
3. **M3 (done):** snippets, images and documents (uploads), users, groups and
   permissions, redirects, collections.
4. **M4 (done):** bulk actions, delete safeguards, the autotranslate tool, docs for
   the extension hook, the first PyPI release.
