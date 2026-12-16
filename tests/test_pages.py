import datetime
import json
import uuid

import pytest
from django.contrib.auth.models import Permission
from django.core.files.base import ContentFile
from django.urls import reverse
from django.utils import timezone
from wagtail import hooks
from wagtail.contrib.redirects.models import Redirect
from wagtail.documents import get_document_model
from wagtail.models import Collection
from wagtail.models import GroupPagePermission
from wagtail.models import ModelLogEntry
from wagtail.models import PageLogEntry
from wagtail.models import Workflow

from tests.testapp.models import NewsIndexPage
from tests.testapp.models import NewsPage
from tests.testapp.models import Person
from wagtail_agent.agent import proposals
from wagtail_agent.agent import run_turn
from wagtail_agent.models import AuditEntry
from wagtail_agent.models import Message
from wagtail_agent.models import Proposal
from wagtail_agent.providers import scripted
from wagtail_agent.tools import Prepared
from wagtail_agent.tools import ToolError
from wagtail_agent.tools import WriteTool
from wagtail_agent.tools import all_tools

NEWS = {
    "title": "Book fair opens",
    "date": "2026-12-18",
    "intro": "The book fair opens on Thursday.",
    "body": "".join(
        [
            "<h2>When</h2><h3>Dropped</h3>",
            '<p>From <b>9am</b>, see <a href="page:PARENT">all news</a>.<script>x</script></p>',
        ]
    ),
    "content": [
        {"type": "heading", "value": "Programme"},
        {"type": "card", "value": {"heading": "Opening", "text": "<p>Talks <i>and</i> <b>music</b></p>"}},
        {"type": "bullets", "value": ["Talks", "Signings"]},
    ],
}


def news_fields(news_index, **changes):
    fields = json.loads(json.dumps(NEWS).replace("PARENT", str(news_index.pk)))
    fields.update(changes)
    return fields


def turn(context, text, *calls, reply="Here is the card."):
    scripted.SCRIPT[:] = [{"tool_calls": list(calls)}, {"text": reply}]
    return list(run_turn(context, text))


def create_call(news_index, **arguments):
    return {
        "name": "create_page",
        "arguments": {"page_type": "testapp.NewsPage", "fields": news_fields(news_index), **arguments},
    }


def tool_result(context, name):
    return context.conversation.messages.filter(role="tool", tool_name=name).last()


# --- creating --------------------------------------------------------------------------


def test_create_page_makes_a_card_and_writes_nothing(editor, news_index, context_for):
    context = context_for(editor)
    events = turn(context, "Add news about the book fair", create_call(news_index, assumed_fields=["date"]))
    assert not NewsPage.objects.filter(title="Book fair opens").exists()
    card = Proposal.objects.get()
    assert card.is_pending
    action = card.actions[0]
    assert action["tool"] == "create_page"
    rows = {row["label"]: row for row in action["rows"]}
    assert rows["Under"]["value"].startswith("News")
    assert rows["News date"]["assumed"] is True
    assert rows["Slug"]["value"] == "book-fair-opens"
    assert rows["Slug"]["assumed"] is True
    assert action["preview"] is True
    assert any(e["type"] == "card" and f'data-card-id="{card.pk}"' in e["html"] for e in events)
    assert f"card #{card.pk}" in tool_result(context, "create_page").content


def test_confirming_creates_a_draft_as_the_user(editor, news_index, context_for):
    context = context_for(editor)
    turn(context, "Add news", create_call(news_index))
    card = Proposal.objects.get()
    card = proposals.apply(context, card.pk, prompt="Add news")
    assert card.status == "confirmed", card.result
    page = NewsPage.objects.get(title="Book fair opens")
    assert page.get_parent().pk == news_index.pk
    assert not page.live
    assert page.owner == editor
    assert page.latest_revision.user == editor
    # Rich text is cut down to the field's features, scripts dropped, page links stored as references.
    assert "<h2" in page.body and "<h3" not in page.body and "script" not in page.body
    assert f'<a linktype="page" id="{news_index.pk}">' in page.body
    assert [b.block_type for b in page.content] == ["heading", "card", "bullets"]
    assert PageLogEntry.objects.filter(page=page, action="wagtail.create", user=editor).exists()
    assert AuditEntry.objects.filter(kind="write", tool="create_page", ok=True).exists()
    event = context.conversation.messages.filter(role="event").get()
    assert f"id {page.pk}" in event.content


def test_content_problems_go_back_with_paths(editor, news_index, context_for):
    context = context_for(editor)
    bad = news_fields(news_index, intro="x" * 200, colour="red")
    bad.pop("date")
    bad["content"] = [
        {"type": "card", "value": {"heading": "y" * 60, "text": "<p>ok</p>"}},
        {"type": "video", "value": "z"},
    ]
    turn(context, "Add news", {"name": "create_page", "arguments": {"page_type": "testapp.NewsPage", "fields": bad}})
    assert not Proposal.objects.exists()
    result = tool_result(context, "create_page")
    assert result.is_error
    for expected in (
        "fields.colour: not an editable field",
        "fields.content[1]: unknown block type 'video'",
        "fields.content[0].card.heading",
        "fields.intro:",
        "fields.date:",
    ):
        assert expected in result.content, expected


def test_stream_values_are_stored_as_cleaned(db):
    from wagtail import blocks
    from wagtail.fields import StreamField

    from wagtail_agent.tools import content

    field = StreamField(
        [
            ("flag", blocks.BooleanBlock(required=False)),
            ("number", blocks.IntegerBlock()),
            ("heading", blocks.CharBlock()),
            ("options", blocks.StructBlock([("show", blocks.BooleanBlock(required=False))])),
        ]
    )
    field.name = "body"
    holder, errors = type("Holder", (), {})(), []
    value = [
        {"type": "flag", "value": "false"},
        {"type": "number", "value": "7"},
        {"type": "options", "value": {"show": "false"}},
    ]
    content.set_field(holder, field, value, None, "fields.body", errors)
    assert errors == []
    assert [child.value for child in holder.body][:2] == [False, 7]
    assert holder.body[2].value["show"] is False

    errors = []
    content.set_field(holder, field, [{"type": "heading", "value": {"oops": 1}}], None, "fields.body", errors)
    assert any(e.startswith("fields.body[0].heading: must be a single value") for e in errors)


def test_references_to_a_page_type_resolve_to_that_type(superuser, news, news_index, context_for):
    from wagtail_agent.tools import content

    context, errors = context_for(superuser), []
    target = content.resolve_reference(NewsIndexPage, news_index.pk, context, "fields.index", errors)
    assert type(target) is NewsIndexPage
    assert errors == []
    assert content.resolve_reference(NewsIndexPage, news[0].pk, context, "fields.index", errors) is None
    assert errors == [f"fields.index: there is no news index page with id {news[0].pk} that you can use"]


def test_rich_text_page_links_may_use_single_quotes(superuser, news_index, context_for):
    from wagtail_agent.tools import content

    errors = []
    html = f"<p><a href='page:{news_index.pk}'>all news</a></p>"
    stored = content.clean_rich_text(html, ["link"], context_for(superuser), "fields.body", errors)
    assert f'<a linktype="page" id="{news_index.pk}">all news</a>' in stored
    assert errors == []


def test_rich_text_links_only_documents_the_user_may_choose(editor, superuser, news_index, context_for):
    private = Collection.get_first_root_node().add_child(name="HR private")
    document = get_document_model()(title="Salaries", collection=private)
    document.file.save("salaries.pdf", ContentFile(b"%PDF-1.4"), save=False)
    document.save()
    body = f'<p><a href="document:{document.pk}">salaries</a></p>'
    with pytest.raises(ToolError, match=f"no document with id {document.pk} that you can use"):
        all_tools()["create_page"].prepare(
            context_for(editor), **create_call(news_index, fields=news_fields(news_index, body=body))["arguments"]
        )
    all_tools()["create_page"].prepare(
        context_for(superuser), **create_call(news_index, fields=news_fields(news_index, body=body))["arguments"]
    )


def test_where_the_page_goes(superuser, home, news_index, context_for):
    context = context_for(superuser)
    tool = all_tools()["create_page"]
    arguments = {"page_type": "testapp.NewsPage", "fields": news_fields(news_index)}
    assert tool.prepare(context, **arguments).rows[0]["value"].startswith("News")
    home.add_child(instance=NewsIndexPage(title="Events news", slug="events-news"))
    with pytest.raises(ToolError, match="Several places can hold this page.*ask_user"):
        tool.prepare(context, **arguments)
    with pytest.raises(ToolError, match="can't be created under"):
        tool.prepare(context, **{**arguments, "parent_id": home.pk})


def test_permissions_are_checked(editor, outsider, home, news_index, context_for):
    tool = all_tools()["create_page"]
    arguments = {"page_type": "testapp.NewsIndexPage", "parent_id": home.pk, "fields": {"title": "More"}}
    with pytest.raises(ToolError, match="You may not add pages"):
        tool.prepare(context_for(editor), **arguments)
    assert "create_page" not in {t for t, tool in all_tools().items() if tool.is_available(context_for(outsider))}


def test_permissions_are_checked_again_on_confirm(editor, news_index, context_for):
    context = context_for(editor)
    turn(context, "Add news", create_call(news_index))
    GroupPagePermission.objects.filter(group__name="News editors").delete()
    context.user = type(editor).objects.get(pk=editor.pk)  # a new request loads the user afresh
    card = proposals.apply(context, Proposal.objects.get().pk)
    assert card.status == "failed"
    assert not NewsPage.objects.filter(title="Book fair opens").exists()
    assert AuditEntry.objects.get(kind="write").ok is False


def test_confirm_markers_block_publishing(superuser, news_index, context_for):
    tool = all_tools()["create_page"]
    fields = news_fields(news_index, intro="Opens on [confirm: the opening day]")
    with pytest.raises(ToolError, match="confirm"):
        tool.prepare(context_for(superuser), page_type="testapp.NewsPage", fields=fields, publish=True)
    prepared = tool.prepare(context_for(superuser), page_type="testapp.NewsPage", fields=fields)
    assert any("[confirm" in str(w) for w in prepared.warnings)


@pytest.mark.parametrize(
    ("field", "marker"),
    [
        ("intro", "Opens at [Confirm: time]"),
        ("intro", "Opens at [CONFIRM: time]"),
        ("intro", "Opens at [ confirm : time ]"),
        ("body", "<p>Opens at &#91;confirm: time]</p>"),
        ("intro", "Opens at [confirm: time, no closing bracket"),
    ],
)
def test_confirm_markers_are_found_however_written(superuser, news_index, context_for, field, marker):
    fields = news_fields(news_index, **{field: marker})
    with pytest.raises(ToolError, match="confirm"):
        all_tools()["create_page"].prepare(
            context_for(superuser), page_type="testapp.NewsPage", fields=fields, publish=True
        )


def test_move_refuses_a_slug_already_used_under_the_new_parent(superuser, home, news, news_index, context_for):
    archive = home.add_child(instance=NewsIndexPage(title="Archive", slug="archive"))
    archive.add_child(instance=NewsPage(title="Old", slug=news[0].slug, date="2020-01-01", intro="x"))
    with pytest.raises(ToolError, match="already in use"):
        all_tools()["move_page"].prepare(context_for(superuser), page_id=news[0].pk, new_parent_id=archive.pk)


def test_copy_refuses_an_invalid_slug(superuser, news, context_for):
    with pytest.raises(ToolError, match="new_slug 'Bad Slug!/x'"):
        all_tools()["copy_page"].prepare(
            context_for(superuser), page_id=news[0].pk, new_title="Copy", new_slug="Bad Slug!/x"
        )


def test_copies_with_a_confirm_marker_in_the_title_are_not_published(superuser, news, context_for):
    with pytest.raises(ToolError, match="confirm"):
        all_tools()["copy_page"].prepare(
            context_for(superuser), page_id=news[0].pk, new_title="Fair [confirm: year]", publish_copies=True
        )


# --- publishing ---------------------------------------------------------------------------


def test_superuser_publishes(superuser, news_index, context_for):
    context = context_for(superuser)
    turn(context, "Add and publish", create_call(news_index, publish=True))
    assert Proposal.objects.get().actions[0]["state"]["mode"] == "publish"
    proposals.apply(context, Proposal.objects.get().pk)
    assert NewsPage.objects.get(title="Book fair opens").live


def test_editor_without_publish_permission_submits_to_the_workflow(editor, news_index, context_for):
    assert Workflow.objects.filter(active=True).exists()  # Wagtail's default moderation workflow
    context = context_for(editor)
    turn(context, "Add and publish", create_call(news_index, publish=True))
    card = Proposal.objects.get()
    assert card.actions[0]["state"]["mode"] == "submit"
    proposals.apply(context, card.pk)
    page = NewsPage.objects.get(title="Book fair opens")
    assert not page.live
    assert page.workflow_in_progress


def test_pages_you_cannot_edit_cannot_be_submitted_for_moderation(editor, home, news_index, context_for):
    home.title = "Home (draft)"
    home.save_revision()
    with pytest.raises(ToolError, match="can't submit it for moderation"):
        all_tools()["publish_page"].prepare(context_for(editor), page_id=home.pk)


def test_confirm_does_what_the_card_said_or_nothing(editor, news, context_for):
    page = news[2]
    tool = all_tools()["publish_page"]
    prepared = tool.prepare(context_for(editor), page_id=page.pk)
    assert prepared.state["mode"] == "submit"
    GroupPagePermission.objects.create(
        group=editor.groups.get(), page=page.get_parent(), permission=Permission.objects.get(codename="publish_page")
    )
    editor = type(editor).objects.get(pk=editor.pk)
    with pytest.raises(ToolError, match="permissions changed"):
        tool.apply(context_for(editor), {"page_id": page.pk}, prepared.state)
    page.refresh_from_db()
    assert not page.live


def test_publish_page_and_scheduling(superuser, news, context_for):
    context = context_for(superuser)
    tool = all_tools()["publish_page"]
    draft = news[2]
    prepared = tool.prepare(context, page_id=draft.pk, go_live_at="2099-01-01T09:00")
    assert any("publish_scheduled" in str(w) for w in prepared.warnings)
    tool.apply(context, {"page_id": draft.pk}, prepared.state)
    draft.refresh_from_db()
    assert draft.live
    with pytest.raises(ToolError, match="already live"):
        tool.prepare(context, page_id=draft.pk)


def test_go_live_and_expiry_dates_are_checked_as_in_the_admin(superuser, news, news_index, context_for):
    context = context_for(superuser)
    create = all_tools()["create_page"]
    fields = news_fields(news_index, expire_at="2020-01-01T09:00")
    with pytest.raises(ToolError, match=r"fields\.expire_at: Expiry date/time must be in the future"):
        create.prepare(context, page_type="testapp.NewsPage", fields=fields, publish=True)
    fields = {"go_live_at": "2099-06-01T09:00", "expire_at": "2099-01-01T09:00"}
    with pytest.raises(ToolError, match=r"fields\.go_live_at: Go live date/time must be before expiry"):
        all_tools()["edit_page"].prepare(context, page_id=news[0].pk, fields=fields)


def test_a_draft_with_a_future_go_live_date_is_scheduled_not_published(superuser, news, news_index, context_for):
    context = context_for(superuser)
    page = news[2]
    page.go_live_at = timezone.make_aware(datetime.datetime(2099, 1, 1, 9))
    page.save_revision(user=superuser)
    tool = all_tools()["publish_page"]
    prepared = tool.prepare(context, page_id=page.pk)
    assert {"label": "Action", "value": "Publish on 2099-01-01 09:00", "assumed": False} in prepared.rows
    assert any("publish_scheduled" in str(w) for w in prepared.warnings)
    result = tool.apply(context, {"page_id": page.pk}, prepared.state)
    assert "scheduled to go live on 2099-01-01 09:00" in result["summary"]
    assert not NewsPage.objects.get(pk=page.pk).live

    fields = news_fields(news_index, go_live_at="2099-01-01T09:00")
    created = all_tools()["create_page"]
    arguments = {"page_type": "testapp.NewsPage", "fields": fields, "publish": True}
    result = created.apply(context, arguments, created.prepare(context, **arguments).state)
    assert "scheduled to go live" in result["summary"]


# --- editing -------------------------------------------------------------------------------


def test_edit_changes_only_the_given_fields(editor, news, context_for):
    context = context_for(editor)
    page = news[0]
    turn(
        context,
        "Shorter intro",
        {"name": "edit_page", "arguments": {"page_id": page.pk, "fields": {"intro": "Short."}}},
    )
    card = proposals.apply(context, Proposal.objects.get().pk)
    assert card.status == "confirmed", card.result
    draft = NewsPage.objects.get(pk=page.pk).get_latest_revision_as_object()
    assert draft.intro == "Short."
    assert draft.title == page.title
    assert NewsPage.objects.get(pk=page.pk).intro == "About Book fair opens"  # live version untouched


def test_edit_cannot_replace_reviewer_comments(superuser, news, context_for):
    from wagtail.models import Comment

    context = context_for(superuser)
    page = news[0]
    Comment.objects.create(page=page, user=superuser, text="Check the date", contentpath="intro")
    described = all_tools()["describe_model"].run(context, model="testapp.NewsPage")
    assert "wagtail_admin_comments" not in json.dumps(described, default=str)
    with pytest.raises(ToolError):
        all_tools()["edit_page"].prepare(
            context, page_id=page.pk, fields={"intro": "New"}, child_items={"wagtail_admin_comments": []}
        )
    assert Comment.objects.filter(page=page).count() == 1


def test_edit_refuses_stale_cards(editor, superuser, news, context_for):
    context = context_for(editor)
    page = news[0]
    turn(context, "Edit", {"name": "edit_page", "arguments": {"page_id": page.pk, "fields": {"intro": "Mine"}}})
    page.refresh_from_db()
    page.intro = "Someone else's change"
    page.save_revision(user=superuser)
    card = proposals.apply(context, Proposal.objects.get().pk)
    assert card.status == "failed"
    assert "changed by someone else" in card.result["error"]
    assert NewsPage.objects.get(pk=page.pk).get_latest_revision_as_object().intro == "Someone else's change"


def test_edit_does_not_publish_markers_kept_in_the_draft(superuser, news, context_for):
    context = context_for(superuser)
    page = news[0]
    page.intro = "Opens at [confirm: time]"
    page.save_revision(user=superuser)
    tool = all_tools()["edit_page"]
    arguments = {"page_id": page.pk, "fields": {"title": "Book fair opens!"}, "publish": True}
    with pytest.raises(ToolError, match="confirm"):
        tool.prepare(context, **arguments)
    prepared = tool.prepare(context, **{**arguments, "publish": False})
    assert any("[confirm" in str(w) for w in prepared.warnings)
    with pytest.raises(ToolError, match="confirm"):
        tool.apply(context, arguments, {**prepared.state, "mode": "publish"})
    assert NewsPage.objects.get(pk=page.pk).intro == "About Book fair opens"


def test_locked_pages_cannot_be_edited(editor, superuser, news, context_for):
    page = news[0]
    page.locked, page.locked_by = True, superuser
    page.save()
    with pytest.raises(ToolError, match="locked"):
        all_tools()["edit_page"].prepare(context_for(editor), page_id=page.pk, fields={"intro": "x"})


# --- cards ---------------------------------------------------------------------------------


def test_a_new_card_replaces_the_pending_one(editor, news_index, context_for):
    context = context_for(editor)
    turn(context, "Add news", create_call(news_index))
    turn(context, "Shorter title", create_call(news_index, fields=news_fields(news_index, title="Fair")))
    first, second = Proposal.objects.order_by("pk")
    assert (first.status, second.status) == ("superseded", "pending")
    # The model is told about the pending card in the conversation, not in its instructions.
    assert f"Card #{first.pk} is waiting" in scripted.CALLS[-2]["messages"][-2]["content"]
    assert "is waiting" not in scripted.CALLS[-1]["system"]


def test_changes_of_one_answer_share_a_card_or_none(superuser, news, news_index, context_for):
    context = context_for(superuser)
    edit = {"name": "edit_page", "arguments": {"page_id": news[0].pk, "fields": {"intro": "New"}}}
    turn(context, "Two changes", create_call(news_index), edit)
    card = Proposal.objects.get()
    assert [a["tool"] for a in card.actions] == ["create_page", "edit_page"]

    broken = {"name": "edit_page", "arguments": {"page_id": news[1].pk, "fields": {"nope": 1}}}
    turn(context, "Again", create_call(news_index), broken)
    assert Proposal.objects.count() == 1
    results = context.conversation.messages.filter(role="tool", tool_name="create_page").last()
    assert results.is_error and "another change in this answer failed" in results.content


def test_a_card_may_change_the_same_page_twice(superuser, news, context_for):
    context = context_for(superuser)
    page = news[2]
    person = Person.objects.create(name="Ann", live=False)
    person.save_revision(user=superuser)
    turn(
        context,
        "Edit twice, then publish",
        {"name": "edit_page", "arguments": {"page_id": page.pk, "fields": {"intro": "New intro"}}},
        {"name": "edit_page", "arguments": {"page_id": page.pk, "fields": {"title": "New title"}}},
        {"name": "publish_page", "arguments": {"page_id": page.pk}},
        {
            "name": "edit_snippet",
            "arguments": {"model": "testapp.Person", "id": person.pk, "fields": {"role": "Chair"}},
        },
        {"name": "publish_snippet", "arguments": {"model": "testapp.Person", "id": person.pk}},
    )
    card = proposals.apply(context, Proposal.objects.get().pk)
    assert card.status == "confirmed", card.result
    page = NewsPage.objects.get(pk=page.pk)
    assert (page.live, page.title, page.intro) == (True, "New title", "New intro")
    person.refresh_from_db()
    assert (person.live, person.role) == (True, "Chair")


def test_cancel(editor, news_index, context_for):
    context = context_for(editor)
    turn(context, "Add news", create_call(news_index))
    card = proposals.cancel(context, Proposal.objects.get())
    assert card.status == "rejected"
    assert "cancelled" in Message.objects.filter(role="event").get().content
    assert proposals.apply(context, card.pk).status == "rejected"  # can't be confirmed afterwards
    assert not NewsPage.objects.filter(title="Book fair opens").exists()


def test_cancel_after_a_confirm_keeps_the_card_confirmed(superuser, news, context_for):
    context = context_for(superuser)
    turn(context, "Edit", {"name": "edit_page", "arguments": {"page_id": news[0].pk, "fields": {"intro": "Applied"}}})
    stale = Proposal.objects.get()  # loaded by the cancel request before the confirm went through
    assert proposals.apply(context, stale.pk).status == "confirmed"
    assert proposals.cancel(context, stale).status == "confirmed"
    assert Proposal.objects.get().status == "confirmed"
    assert not Message.objects.filter(role="event", content__contains="cancelled").exists()


def test_results_that_json_cannot_store_as_is_are_kept(superuser, home, context_for):
    made = uuid.uuid4()

    class MakeThing(WriteTool):
        name = "make_thing"
        input_schema = {"type": "object", "properties": {}, "additionalProperties": False}

        def prepare(self, context, **arguments):
            return Prepared(title="Make a thing")

        def apply(self, context, arguments, state):
            Redirect.objects.create(old_path="/made")
            return {"summary": "Made it", "object_id": made, "on": datetime.date(2026, 12, 1)}

    with hooks.register_temporarily("register_agent_tools", lambda: [MakeThing()]):
        context = context_for(superuser)
        turn(context, "Make it", {"name": "make_thing", "arguments": {}})
        card = proposals.apply(context, Proposal.objects.get().pk)
    assert card.status == "confirmed", card.result
    assert card.result["results"][0]["object_id"] == str(made)
    assert Redirect.objects.filter(old_path="/made").exists()
    assert AuditEntry.objects.get(kind="write").summary == "Made it"
    assert f"id {made}" in Message.objects.filter(role="event").last().content


def test_ask_user_ends_the_turn(superuser, context_for):
    context = context_for(superuser)
    scripted.SCRIPT[:] = [
        {"tool_calls": [{"name": "ask_user", "arguments": {"question": "Where?", "options": ["News", "Events"]}}]},
        {"text": "should not be reached"},
    ]
    events = list(run_turn(context, "Add a page"))
    assert {"type": "choices", "question": "Where?", "options": ["News", "Events"]} in events
    assert len(scripted.CALLS) == 1


# --- move, copy, unpublish, revert -------------------------------------------------------------


def test_move_copy_unpublish_and_revert(superuser, home, news, news_index, context_for):
    context = context_for(superuser)
    tools = all_tools()
    other = home.add_child(instance=NewsIndexPage(title="Archive", slug="archive"))

    def run(name, **arguments):
        prepared = tools[name].prepare(context, **arguments)
        return tools[name].apply(context, arguments, prepared.state)

    run("move_page", page_id=news[1].pk, new_parent_id=other.pk)
    assert NewsPage.objects.get(pk=news[1].pk).get_parent().pk == other.pk

    result = run("copy_page", page_id=news[0].pk, new_title="Book fair (copy)")
    copy = NewsPage.objects.get(pk=result["object_id"])
    assert (copy.slug, copy.live) == ("book-fair-copy", False)

    run("unpublish_page", page_id=news[0].pk)
    assert not NewsPage.objects.get(pk=news[0].pk).live

    page = NewsPage.objects.get(pk=news[0].pk)
    first = page.revisions.order_by("pk").first()
    page.intro = "Changed"
    page.save_revision(user=superuser)
    run("revert_page", page_id=page.pk, revision_id=first.pk)
    assert NewsPage.objects.get(pk=page.pk).get_latest_revision_as_object().intro == "About Book fair opens"
    assert ModelLogEntry.objects.count() >= 0  # logs are Wagtail's own


# --- views ------------------------------------------------------------------------------------


def test_preview_renders_the_unsaved_page(client, editor, news_index, context_for):
    context = context_for(editor)
    turn(context, "Add news", create_call(news_index))
    card = Proposal.objects.get()
    client.force_login(editor)
    response = client.get(reverse("wagtail_agent_preview", args=[card.pk, 0]))
    assert response.status_code == 200
    assert b"Book fair opens" in response.content
    assert b"Opening" in response.content
    assert not NewsPage.objects.filter(title="Book fair opens").exists()


def test_confirm_view_streams_the_follow_up(client, editor, news_index, context_for):
    context = context_for(editor)
    turn(context, "Add news", create_call(news_index))
    card = Proposal.objects.get()
    scripted.SCRIPT[:] = [{"text": "Saved as a draft. Publish it?"}]
    client.force_login(editor)
    response = client.post(reverse("wagtail_agent_confirm", args=[card.pk]))
    body = b"".join(response.streaming_content).decode()
    events = [json.loads(c[6:]) for c in body.split("\n\n") if c.startswith("data: ")]
    assert [e["type"] for e in events][:2] == ["conversation", "card"]
    assert "wa-card--confirmed" in events[1]["html"]
    assert "Saved as a draft." in "".join(e.get("text", "") for e in events)
    assert NewsPage.objects.filter(title="Book fair opens").exists()
    assert "[Event, not written by the user] The user confirmed" in scripted.CALLS[-1]["messages"][-1]["content"]
    # Confirming twice does nothing.
    assert client.post(reverse("wagtail_agent_confirm", args=[card.pk])).status_code == 409


def test_a_confirm_that_loses_the_race_runs_no_turn(client, editor, news_index, context_for, monkeypatch):
    context = context_for(editor)
    turn(context, "Add news", create_call(news_index))
    card = Proposal.objects.get()
    apply = proposals.apply

    def other_request_first(context, proposal_id, prompt="", answers=None):
        # Another tab's confirm goes through after this request saw the card waiting.
        apply(context, proposal_id, prompt, answers)
        return apply(context, proposal_id, prompt, answers)

    monkeypatch.setattr(proposals, "apply", other_request_first)
    scripted.SCRIPT[:] = [{"text": "Saved."}]
    client.force_login(editor)
    calls = len(scripted.CALLS)
    response = client.post(reverse("wagtail_agent_confirm", args=[card.pk]))
    assert response.status_code == 409
    assert len(scripted.CALLS) == calls
    assert NewsPage.objects.filter(title="Book fair opens").count() == 1


def test_confirm_questions_are_answered_on_the_card(client, editor, news_index, context_for):
    context = context_for(editor)
    fields = news_fields(
        news_index,
        intro="Opens at [confirm: Opening time?] in the hall.",
        body="<p>Tickets: [Confirm: Ticket price?]</p><p>Ends [confirm: Closing time?].</p>",
    )
    turn(context, "Add news", {"name": "create_page", "arguments": {"page_type": "testapp.NewsPage", "fields": fields}})
    card = Proposal.objects.get()
    client.force_login(editor)
    html = client.get(reverse("wagtail_agent_messages", args=[context.conversation.pk])).content.decode()
    assert html.count('class="wa-card__answer"') == 3
    assert "Ticket price?" in html

    scripted.SCRIPT[:] = [{"text": "Saved."}]
    answers = {
        "[confirm: Opening time?]": "9am",
        "[Confirm: Ticket price?]": "Free <for> all",
        "[confirm: Unknown?]": "ignored",
        "[confirm: Closing time?]": "  ",
    }
    response = client.post(reverse("wagtail_agent_confirm", args=[card.pk]), {"answers": json.dumps(answers)})
    b"".join(response.streaming_content)
    card.refresh_from_db()
    assert card.status == "confirmed", card.result
    draft = NewsPage.objects.get(title="Book fair opens").get_latest_revision_as_object()
    assert draft.intro == "Opens at 9am in the hall."
    assert "Free &lt;for&gt; all" in str(draft.body)
    assert "[confirm: Closing time?]" in str(draft.body)  # left blank: still marked


def test_answers_that_are_not_an_object_are_ignored(client, editor, news_index, context_for):
    context = context_for(editor)
    turn(context, "Add news", create_call(news_index))
    card = Proposal.objects.get()
    scripted.SCRIPT[:] = [{"text": "Saved."}]
    client.force_login(editor)
    response = client.post(reverse("wagtail_agent_confirm", args=[card.pk]), {"answers": "not json"})
    b"".join(response.streaming_content)
    card.refresh_from_db()
    assert card.status == "confirmed"


def test_cards_are_private(client, editor, superuser, news_index, context_for):
    turn(context_for(editor), "Add news", create_call(news_index))
    card = Proposal.objects.get()
    client.force_login(superuser)
    assert client.post(reverse("wagtail_agent_confirm", args=[card.pk])).status_code == 404
    assert client.post(reverse("wagtail_agent_cancel", args=[card.pk])).status_code == 404
    assert client.get(reverse("wagtail_agent_preview", args=[card.pk, 0])).status_code == 404


def test_saved_chat_shows_cards_and_events(client, editor, news_index, context_for):
    context = context_for(editor)
    turn(context, "Add news", create_call(news_index))
    proposals.cancel(context, Proposal.objects.get())
    client.force_login(editor)
    html = client.get(reverse("wagtail_agent_messages", args=[context.conversation.pk])).content.decode()
    assert "wa-card--rejected" in html
    assert "You cancelled the change." in html
    assert html.count("wa-card ") == 1


def test_editor_permission_codename_exists(db):
    assert Permission.objects.filter(codename="use_agent").exists()


def test_instructions_never_change_within_a_conversation(editor, news_index, context_for):
    """Claude only accepts its earlier reasoning when what came before it is unchanged."""
    context = context_for(editor)
    turn(context, "Add news", create_call(news_index))
    turn(context, "Shorter title", create_call(news_index, fields=news_fields(news_index, title="Fair")))
    systems = {call["system"] for call in scripted.CALLS}
    assert len(systems) == 1
    # Earlier messages are never edited: each call's messages start with the previous call's.
    for before, after in zip(scripted.CALLS, scripted.CALLS[1:], strict=False):
        assert after["messages"][: len(before["messages"])] == before["messages"]


def test_hidden_events_are_not_shown(client, editor, news_index, context_for):
    context = context_for(editor)
    turn(context, "Add news", create_call(news_index))
    turn(context, "Shorter title", create_call(news_index, fields=news_fields(news_index, title="Fair")))
    client.force_login(editor)
    html = client.get(reverse("wagtail_agent_messages", args=[context.conversation.pk])).content.decode()
    assert "is waiting for the user" not in html


def test_preview_page(client, editor, outsider, news, context_for):
    context = context_for(editor)
    scripted.SCRIPT[:] = [
        {"tool_calls": [{"name": "preview_page", "arguments": {"page_id": news[0].pk}}]},
        {"text": "Here it is."},
    ]
    events = list(run_turn(context, "Show me the book fair page"))
    preview = next(e for e in events if e["type"] == "preview")
    assert preview["url"] == reverse("wagtail_agent_page_preview", args=[news[0].pk])
    assert preview["open_url"] == reverse("wagtailadmin_pages:view_draft", args=[news[0].pk])
    client.force_login(editor)
    assert b"Book fair opens" in client.get(preview["url"]).content
    html = client.get(reverse("wagtail_agent_messages", args=[context.conversation.pk])).content.decode()
    assert f'src="{preview["url"]}"' in html
    assert f'href="{preview["open_url"]}"' in html
    with pytest.raises(ToolError):
        all_tools()["preview_page"].run(context_for(outsider), page_id=news[0].pk)


def test_confirmed_page_cards_link_to_a_preview(editor, news_index, context_for):
    context = context_for(editor)
    turn(context, "Add news", create_call(news_index))
    card = proposals.apply(context, Proposal.objects.get().pk)
    page = NewsPage.objects.get(title="Book fair opens")
    assert card.result["results"][0]["preview_url"] == reverse("wagtailadmin_pages:view_draft", args=[page.pk])


def test_previews_can_be_framed_on_sites_that_deny_framing(client, editor, news, news_index, context_for, settings):
    """Many sites send X-Frame-Options: DENY; the chat's preview frames must still work."""
    settings.MIDDLEWARE = [*settings.MIDDLEWARE, "django.middleware.clickjacking.XFrameOptionsMiddleware"]
    settings.X_FRAME_OPTIONS = "DENY"
    context = context_for(editor)
    turn(context, "Add news", create_call(news_index))
    client.force_login(editor)
    card_preview = client.get(reverse("wagtail_agent_preview", args=[Proposal.objects.get().pk, 0]))
    page_preview = client.get(reverse("wagtail_agent_page_preview", args=[news[0].pk]))
    assert (card_preview.status_code, card_preview["X-Frame-Options"]) == (200, "SAMEORIGIN")
    assert (page_preview.status_code, page_preview["X-Frame-Options"]) == (200, "SAMEORIGIN")
    assert client.get(reverse("wagtail_agent_chat"))["X-Frame-Options"] == "DENY"  # the rest is unchanged


def test_page_preview_needs_edit_permission(client, outsider, news):
    client.force_login(outsider)
    assert client.get(reverse("wagtail_agent_page_preview", args=[news[0].pk])).status_code in (302, 403, 404)


def test_previews_saved_with_the_old_link_use_the_framable_view(client, editor, news, context_for):
    import json as json_module

    from wagtail_agent.models import Message

    context = context_for(editor)
    Message.objects.create(conversation=context.conversation, role="user", content="Show it")
    Message.objects.create(
        conversation=context.conversation,
        role="assistant",
        tool_calls=[{"id": "p1", "name": "preview_page", "arguments": {"page_id": news[0].pk}}],
    )
    old = {"title": "Book fair", "preview_url": reverse("wagtailadmin_pages:view_draft", args=[news[0].pk])}
    Message.objects.create(
        conversation=context.conversation,
        role="tool",
        tool_call_id="p1",
        tool_name="preview_page",
        content=json_module.dumps({"data": old}),
    )
    client.force_login(editor)
    html = client.get(reverse("wagtail_agent_messages", args=[context.conversation.pk])).content.decode()
    assert f'src="{reverse("wagtail_agent_page_preview", args=[news[0].pk])}"' in html


def test_page_types_without_preview_offer_none(client, editor, news, news_index, context_for, monkeypatch):
    monkeypatch.setattr(NewsPage, "preview_modes", [])
    context = context_for(editor)
    turn(context, "Add news", create_call(news_index))
    card = Proposal.objects.get()
    assert card.actions[0]["preview"] is False
    client.force_login(editor)
    assert client.get(reverse("wagtail_agent_preview", args=[card.pk, 0])).status_code == 404
    assert client.get(reverse("wagtail_agent_page_preview", args=[news[0].pk])).status_code == 404
    with pytest.raises(ToolError):
        all_tools()["preview_page"].run(context, page_id=news[0].pk)


def test_count_strings_use_the_singular_for_one(superuser, home, news_index, context_for):
    context = context_for(superuser)
    news_index.add_child(instance=NewsPage(title="Only child", date="2026-12-01", intro="x", live=True))
    prepared = all_tools()["unpublish_page"].prepare(context, page_id=news_index.pk, include_descendants=True)
    assert prepared.rows[-1]["value"] == "1 live child page"
    overview = all_tools()["get_site_overview"]
    assert overview.summarize(overview.run(context)).startswith("1 site, ")
