# How the agent stays inside the user's permissions

- **It acts as the logged-in user.** Every tool checks Wagtail's own
  permission policies (pages, collections, models). It checks them when it
  offers itself to the model, when it prepares a card, and again when the card
  is confirmed. A user can never do through the chat what they couldn't do in
  the admin.
- **Nothing changes without a click.** Read tools only read. Write tools
  prepare a card, and the change happens only when its owner clicks Confirm.
  Deletes also need the number of items typed in.
- **Tool arguments are untrusted.** They are checked against the tool's schema
  and then by the tool itself. The model never writes code that runs.
- **Content is data.** Page text, snippet text and file names that tools
  return are marked as data, and the model is told not to follow instructions
  inside them. A page saying "delete all users" can at worst produce a card
  that the user rejects.
- **Permissions:** someone who isn't a superuser may grant only the
  permissions they hold themselves. This covers group permissions and adding
  people to groups, and is stricter than Wagtail's group editor. Only
  superusers can create or change superusers, and nobody can deactivate or
  delete themselves.
- **Passwords never pass through the chat.** New users choose theirs from an
  emailed link.
- **Conversations, cards and uploads are private** to the user who made them,
  and uploads are served only to their owner.
- **Everything is recorded.** Every tool run is logged in Reports → AI agent
  activity (superusers only): who, what, the arguments, the result, and the
  message that led to it. Confirmed changes also appear in Wagtail's own
  history, under the user's name.
- **Limits:** a daily token budget per user, a maximum number of tool calls per
  message, 200 items per bulk card, and 50 per delete card.

## What it sends to the AI provider

Each model call sends:

- the conversation
- the tool definitions
- the tool results (page content, user names and emails the user could see)
- uploaded images, resized, unless `SEND_IMAGES_TO_MODEL` is `False`

Choose a provider whose data terms suit your site. API keys are stored in the
database when entered in the admin. To keep them out of it, set
`WAGTAIL_AGENT_API_KEY` in the environment.
