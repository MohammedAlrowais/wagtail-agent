# Demo site

A small Wagtail site for trying wagtail-agent by hand (news pages, a category
snippet, an admin and an editor). From the repository root:

    .venv/bin/python dev/manage.py migrate
    .venv/bin/python dev/manage.py seed_demo
    .venv/bin/python dev/manage.py runserver 8010

Open http://localhost:8010/admin/ and log in as `admin` / `admin` (superuser)
or `editor` / `editor` (can edit news, uses the agent). These logins are for
this local demo only.

Choose the AI provider, paste its key and pick the model in Settings → AI agent
(Test connection, then Save), as on any site.

To check the agent against that real model on a throwaway copy of this database:

    .venv/bin/python dev/live_check.py --dry-run   # shows the provider and model it will use
    .venv/bin/python dev/live_check.py To try the chat without a key,
start it with `DEMO_SCRIPTED=1`: a fake model searches pages for the last word
you type and lists them.
