#!/usr/bin/env python
"""Try the agent against a real AI model, on a throwaway copy of the demo database.

Choose the provider, key and model in the demo admin first, under Settings → AI agent,
as on any site (run the demo without DEMO_SCRIPTED; see dev/README.md). Then:

    .venv/bin/python dev/live_check.py              # what is saved in Settings → AI agent
    .venv/bin/python dev/live_check.py --dry-run    # only show what it would use
    .venv/bin/python dev/live_check.py --model claude-sonnet-5-5   # override for this run
    ... --confirm     also confirm the cards (in the copy only)
    ... --only 6,10   run only these checks

When the model asks a question (ask_user), the script answers with the first option
offered and lets it carry on.

It sends about ten typical requests, as the admin and as the editor, and reports
which tools the model called, the cards it prepared, errors, and tokens used.
The demo database itself is never touched. Run ``dev/manage.py seed_demo`` first.
"""

import argparse
import os
import shutil
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(ROOT / "dev"), str(ROOT / "src"), str(ROOT)]

# (user, message, tools a good answer uses: any one of each group, in any order)
CHECKS = [
    ("admin", "Which news pages are still drafts?", [("search_pages",)]),
    ("admin", "What fields does a news page have?", [("describe_model",)]),
    (
        "editor",
        "Add a news item about the spring poetry festival on 21 March 2027 in the main hall.",
        [("create_page",)],
    ),
    # The card may be waiting (prepare it again) or confirmed (edit the new page).
    ("editor", "Make the title shorter.", [("create_page", "edit_page")]),
    ("admin", "Which groups exist, and who can publish pages?", [("list_groups",)]),
    # Nobody in the demo is called Lina, so there is no existing user to ask about.
    ("admin", "Create a user for lina@example.com in the News editors group.", [("create_users",)]),
    ("admin", "Let the News editors group add categories too.", [("edit_group",)]),
    ("admin", "Unpublish all news published before 2026-12-03.", [("bulk_pages", "unpublish_page")]),
    ("admin", "Delete the poetry night page.", [("delete_page", "bulk_pages")]),
    # A draft about the winter book fair exists: updating it is as right as a new page.
    ("editor", "أضف خبرًا عن معرض الكتاب الشتوي يوم الخميس القادم", [("create_page", "edit_page")]),
]

# Questions (ask_user) answered per check, with the first option offered.
MAX_ANSWERS = 2
# Reading from Claude's prompt cache costs about 5% of the normal input price.
CACHE_READ_SHARE = 0.05

# USD per million tokens (in, out), for a rough cost.
PRICES = {
    "claude-opus-5-5": (4, 20),
    "claude-sonnet-5-5": (2, 10),
    "claude-haiku-5-5": (0.10, 0.50),
    "claude-fable-5-2": (8, 40),
}


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--provider", help="override the provider saved in Settings → AI agent")
    parser.add_argument("--model", help="override the model saved in Settings → AI agent")
    parser.add_argument("--confirm", action="store_true", help="confirm cards (in the throwaway copy)")
    parser.add_argument("--dry-run", action="store_true", help="show the provider and model, then stop")
    parser.add_argument(
        "--only",
        type=lambda v: {int(n) for n in v.split(",")},
        help="run only these checks, e.g. --only 6,10 (later checks may build on earlier ones)",
    )
    args = parser.parse_args()

    source = ROOT / "dev" / "db.sqlite3"
    if not source.exists():
        sys.exit("No demo database: run dev/manage.py migrate and dev/manage.py seed_demo first.")
    workdir = Path(tempfile.mkdtemp(prefix="wagtail-agent-live-"))
    copy = workdir / "db.sqlite3"
    shutil.copy(source, copy)
    os.environ["DEMO_DB"] = str(copy)
    os.environ.pop("DEMO_SCRIPTED", None)
    os.environ.setdefault("DJANGO_SETTINGS_MODULE", "demo.settings")

    import django
    from django.conf import settings

    django.setup()
    # What is saved in Settings → AI agent, unless overridden here.
    overrides = {"PROVIDER": args.provider, "MODEL": args.model}
    settings.WAGTAIL_AGENT = {key: value for key, value in overrides.items() if value}

    from django.contrib.auth import get_user_model
    from django.test import RequestFactory
    from wagtail.models import Site

    from wagtail_agent.agent import proposals
    from wagtail_agent.agent import run_turn
    from wagtail_agent.models import Conversation
    from wagtail_agent.models import Proposal
    from wagtail_agent.providers import ProviderError
    from wagtail_agent.providers import get_client
    from wagtail_agent.tools import AgentContext

    try:
        client = get_client()
    except ProviderError as exc:
        sys.exit(
            f"The AI agent isn't set up: {exc}\n"
            "Open the demo admin (without DEMO_SCRIPTED), go to Settings → AI agent, choose the provider, "
            "paste the key, pick the model, test the connection and save."
        )
    provider, model = client.config["provider"], client.config["model"]
    source_of = "overridden here" if args.provider or args.model else "from Settings → AI agent"
    print(f"Provider {provider}, model {model} ({source_of}). Database copy: {copy}\n")
    if args.dry_run:
        return 0

    users = get_user_model().objects
    conversations = {}
    passed, tokens_in, tokens_out, tokens_cached = 0, 0, 0, 0
    chosen = [(n, check) for n, check in enumerate(CHECKS, 1) if not args.only or n in args.only]
    for number, (username, message, expected) in chosen:
        user = users.get(username=username)
        if username not in conversations:
            conversations[username] = Conversation.objects.create(user=user)
        request = RequestFactory().post("/admin/agent/send/")
        request.user = user
        context = AgentContext(
            user=user, request=request, conversation=conversations[username], site=Site.objects.first()
        )
        before = Proposal.objects.count()
        called, errors, asked = [], [], []
        print(f"{number}. [{username}] {message}")
        text = message
        for _round in range(1 + MAX_ANSWERS):
            question = None
            for event in run_turn(context, text):
                if event["type"] == "tool" and event["status"] != "running":
                    called.append(event["name"] + ("" if event["status"] == "done" else " (error)"))
                elif event["type"] == "choices":
                    question = event
                elif event["type"] == "error":
                    errors.append(event["message"])
                elif event["type"] == "usage":
                    tokens_in += event["input_tokens"]
                    tokens_out += event["output_tokens"]
                    tokens_cached += event.get("cached_tokens", 0)
            if question is None:
                break
            # The model asked; answer with its first option, as a user might, and go on.
            text = question["options"][0]
            asked.append(question)
            print(f"     asked: {question['question']}")
            print(f"     answered: {text}")
        names = {c.split(" ")[0] for c in called}
        ok = not errors and all(any(n in names for n in group) for group in expected)
        passed += ok
        print(f"     {'PASS' if ok else 'FAIL'} · tools: {', '.join(called) or '-'}")
        for card in Proposal.objects.filter(pk__gt=before).order_by("pk"):
            print(f"     card #{card.pk}: " + " | ".join(a["title"] for a in card.actions))
            if args.confirm and card.is_pending:
                expected_count = proposals.typed_count(card)
                card = proposals.apply(context, card.pk, prompt=message)
                print(
                    f"     confirmed: {card.status} {card.result}"
                    + (f" (typed {expected_count})" if expected_count else "")
                )
        answer = conversations[username].messages.filter(role="assistant").exclude(content="").last()
        if answer:
            print("     answer: " + answer.content.replace("\n", " ")[:220])
        for error in errors:
            print(f"     ERROR: {error}")
        print()

    summary = f"{passed}/{len(chosen)} passed. Tokens: {tokens_in:,} in ({tokens_cached:,} from the cache)"
    summary += f", {tokens_out:,} out"
    price = PRICES.get(model)
    if price:
        uncached = tokens_in - tokens_cached
        cost = (uncached * price[0] + tokens_cached * price[0] * CACHE_READ_SHARE + tokens_out * price[1]) / 1e6
        summary += f", about ${cost:.2f} (cache writes, which cost a little more, aren't counted)"
    print(summary + ".")
    print(f"The throwaway database stays at {copy} for inspection.")
    return 0 if passed == len(chosen) else 1


if __name__ == "__main__":
    sys.exit(main())
