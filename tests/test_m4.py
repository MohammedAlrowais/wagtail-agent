import datetime
from unittest import mock

import pytest
from django.contrib.auth.models import Group
from django.contrib.auth.models import Permission
from django.urls import reverse
from wagtail.images import get_image_model
from wagtail.images.tests.utils import get_test_image_file
from wagtail.models import Collection
from wagtail.models import GroupCollectionPermission
from wagtail.models import GroupPagePermission
from wagtail.models import Locale
from wagtail.models import Page
from wagtail.models import ReferenceIndex
from wagtail.models import Site

from tests.testapp.models import Category
from tests.testapp.models import NewsIndexPage
from tests.testapp.models import NewsPage
from tests.testapp.models import Person
from wagtail_agent.agent import run_turn
from wagtail_agent.models import AuditEntry
from wagtail_agent.models import Proposal
from wagtail_agent.providers import scripted
from wagtail_agent.tools import ToolError
from wagtail_agent.tools import all_tools


def card(context, *calls):
    scripted.SCRIPT[:] = [{"tool_calls": list(calls)}, {"text": "Card ready."}]
    list(run_turn(context, "Do it"))
    return Proposal.objects.filter(conversation=context.conversation).last()


def run(context, tool_name, /, **arguments):
    tool = all_tools()[tool_name]
    prepared = tool.prepare(context, **arguments)
    return prepared, tool.apply(context, arguments, prepared.state)


# --- deleting ----------------------------------------------------------------------------------


def test_delete_card_shows_impact_and_needs_the_typed_count(client, superuser, news, news_index, context_for):
    context = context_for(superuser)
    # Another page links to the first news page.
    other = news[1]
    other.body = f'<p>See <a linktype="page" id="{news[0].pk}">the fair</a></p>'
    other.save_revision().publish()
    ReferenceIndex.create_or_update_for_object(other)

    proposal = card(context, {"name": "delete_page", "arguments": {"page_id": news_index.pk}})
    action = proposal.actions[0]
    assert action["danger"] is True
    assert action["confirm_count"] == 4  # the index and its 3 news pages
    rows = {row["label"]: row["value"] for row in action["rows"]}
    assert rows["With its child pages"].startswith("3:")
    assert any("recycle bin" in w for w in action["warnings"])
    assert any("live" in w and "unpublish" in w for w in action["warnings"])

    client.force_login(superuser)
    html = client.get(reverse("wagtail_agent_messages", args=[context.conversation.pk])).content.decode()
    assert "wa-card--danger" in html and 'data-expected="4"' in html
    # Wrong or missing number: refused, nothing deleted.
    assert client.post(reverse("wagtail_agent_confirm", args=[proposal.pk]), {"typed": "3"}).status_code == 400
    assert NewsPage.objects.count() == 3
    scripted.SCRIPT[:] = [{"text": "Deleted."}]
    response = client.post(reverse("wagtail_agent_confirm", args=[proposal.pk]), {"typed": "4"})
    b"".join(response.streaming_content)
    assert NewsPage.objects.count() == 0
    assert AuditEntry.objects.filter(kind="write", tool="delete_page", ok=True).exists()


def test_page_usage_is_listed(superuser, news, context_for):
    other = news[1]
    other.body = f'<p>See <a linktype="page" id="{news[0].pk}">the fair</a></p>'
    other.save_revision().publish()
    ReferenceIndex.create_or_update_for_object(other)
    prepared = all_tools()["delete_page"].prepare(context_for(superuser), page_id=news[0].pk)
    used = next(row for row in prepared.rows if row["label"] == "Used in")
    assert "Library hours" in used["value"]
    assert any("Links to these pages" in w for w in prepared.warnings)


def test_delete_rules(editor, superuser, home, news, context_for, django_user_model):
    tools = all_tools()
    with pytest.raises(ToolError, match="home page"):
        tools["delete_page"].prepare(context_for(superuser), page_id=home.pk)
    with pytest.raises(ToolError, match="may not delete"):
        tools["delete_page"].prepare(context_for(editor), page_id=news[0].pk)  # editors can't delete others' pages
    with pytest.raises(ToolError, match="yourself"):
        tools["delete_user"].prepare(context_for(superuser), user_id=superuser.pk)
    prepared = tools["delete_user"].prepare(context_for(superuser), user_id=editor.pk)
    assert any("Deactivating" in str(w) for w in prepared.warnings)
    assert prepared.confirm_count == 1


def test_the_delete_cap_covers_all_deletes_of_a_card(superuser, news, context_for, monkeypatch):
    from wagtail_agent.agent import proposals

    monkeypatch.setattr(proposals, "MAX_DELETE", 2)
    context = context_for(superuser)
    calls = [{"id": f"d{p.pk}", "name": "delete_page", "arguments": {"page_id": p.pk}} for p in news]
    assert card(context, *calls) is None  # 3 pages in all: no card
    assert context.conversation.messages.filter(role="tool", content__contains="at most 2").count() == 3
    assert NewsPage.objects.count() == 3


def test_a_card_cannot_delete_the_same_page_twice(superuser, news_index, news, context_for):
    context = context_for(superuser)
    proposal = card(
        context,
        {"id": "a", "name": "delete_page", "arguments": {"page_id": news_index.pk}},
        {"id": "b", "name": "bulk_pages", "arguments": {"action": "delete", "ids": [news[0].pk]}},
    )
    assert proposal is None  # news[0] goes with its parent: the typed count would be 5 for 4 pages
    assert context.conversation.messages.filter(role="tool", content__contains="delete the same item").count() == 2


def test_delete_page_refuses_changed_subtrees(superuser, news_index, news, context_for):
    context = context_for(superuser)
    tool = all_tools()["delete_page"]
    prepared = tool.prepare(context, page_id=news_index.pk)
    news_index.add_child(instance=NewsPage(title="Late", date=datetime.date(2026, 1, 1), intro="x"))
    with pytest.raises(ToolError, match="changed since"):
        tool.apply(context, {"page_id": news_index.pk}, prepared.state)


def test_deleting_a_page_above_another_sites_home_page_is_refused(superuser, home, context_for):
    context = context_for(superuser)
    section = home.add_child(instance=NewsIndexPage(title="Microsites", slug="microsites"))
    micro = section.add_child(instance=NewsIndexPage(title="Micro home", slug="micro-home"))
    Site.objects.create(hostname="micro.example.com", port=80, root_page=micro, site_name="Micro")
    with pytest.raises(ToolError, match="home page of the site"):
        all_tools()["delete_page"].prepare(context, page_id=section.pk)
    with pytest.raises(ToolError, match="site's home page is under it"):
        all_tools()["bulk_pages"].prepare(context, action="delete", ids=[section.pk])
    assert Site.objects.count() == 2


def test_delete_page_says_its_aliases_are_kept(superuser, home, news, context_for):
    mirror = home.add_child(instance=NewsIndexPage(title="Mirror", slug="mirror"))
    alias = news[0].create_alias(parent=mirror, update_slug="fair-alias")
    prepared, _result = run(context_for(superuser), "delete_page", page_id=news[0].pk)
    assert any("1 alias (Book fair opens) is not deleted" in w for w in prepared.warnings)
    assert Page.objects.get(pk=alias.pk).alias_of_id is None  # Wagtail keeps it as an ordinary page


def test_delete_other_objects(superuser, context_for):
    context = context_for(superuser)
    category = Category.objects.create(name="Old", slug="old")
    run(context, "delete_snippet", model="testapp.Category", id=category.pk)
    assert not Category.objects.exists()
    group = Group.objects.create(name="Temporary")
    run(context, "delete_group", group_id=group.pk)
    assert not Group.objects.filter(name="Temporary").exists()
    from wagtail.models import Collection

    full = Collection.get_first_root_node().add_child(name="Full")
    full.add_child(name="Inner")
    with pytest.raises(ToolError, match="isn't empty"):
        all_tools()["delete_collection"].prepare(context, collection_id=full.pk)


# --- bulk ------------------------------------------------------------------------------------


def test_bulk_publish_freezes_the_list_and_skips_what_it_cannot(editor, superuser, news, news_index, context_for):
    news[2].intro = "Draft with [confirm: the date]"
    news[2].save_revision()
    prepared = all_tools()["bulk_pages"].prepare(
        context_for(superuser), action="publish", filter={"parent_id": news_index.pk}
    )
    rows = {row["label"]: row["value"] for row in prepared.rows}
    assert "Poetry night (has [confirm" in rows["Skipped"]  # a draft with a marker is never published
    assert prepared.state["ids"] == [news[0].pk, news[1].pk]


def test_bulk_unpublish_by_date(superuser, news, news_index, context_for):
    context = context_for(superuser)
    NewsPage.objects.filter(pk=news[0].pk).update(first_published_at=datetime.datetime(2023, 5, 1, tzinfo=datetime.UTC))
    prepared, result = run(
        context, "bulk_pages", action="unpublish", filter={"parent_id": news_index.pk, "published_before": "2024-01-01"}
    )
    assert prepared.state["ids"] == [news[0].pk]
    assert not NewsPage.objects.get(pk=news[0].pk).live
    assert NewsPage.objects.get(pk=news[1].pk).live


def test_bulk_tags_and_fields(superuser, news, context_for):
    context = context_for(superuser)
    ids = [news[0].pk, news[1].pk]
    run(context, "bulk_pages", action="add_tags", ids=ids, tags=["fair", "2026"])
    run(context, "bulk_pages", action="set_fields", ids=ids, fields={"intro": "Updated intro"})
    for pk in ids:
        draft = NewsPage.objects.get(pk=pk).get_latest_revision_as_object()
        assert sorted(t.name for t in draft.tags.all()) == ["2026", "fair"]
        assert draft.intro == "Updated intro"


def test_bulk_delete_card_shows_the_impact(superuser, news, context_for):
    other = news[1]
    other.body = f'<p>See <a linktype="page" id="{news[0].pk}">the fair</a></p>'
    other.save_revision().publish()
    ReferenceIndex.create_or_update_for_object(other)
    prepared = all_tools()["bulk_pages"].prepare(context_for(superuser), action="delete", ids=[news[0].pk])
    used = next(row for row in prepared.rows if row["label"] == "Used in")
    assert "Library hours" in used["value"]
    assert any("recycle bin" in w for w in prepared.warnings)
    assert any("live" in w and "unpublish" in w for w in prepared.warnings)
    assert any("Links to these pages" in w for w in prepared.warnings)


def test_bulk_delete_counts_child_pages_and_is_capped(superuser, home, news_index, news, context_for, monkeypatch):
    from wagtail_agent.tools import bulk

    context = context_for(superuser)
    prepared = all_tools()["bulk_pages"].prepare(context, action="delete", ids=[news_index.pk, news[0].pk])
    assert prepared.state["ids"] == [news_index.pk]  # the news page goes with its parent anyway
    assert prepared.confirm_count == 4
    monkeypatch.setattr(bulk, "MAX_DELETE", 2)
    with pytest.raises(ToolError, match="at most 2"):
        all_tools()["bulk_pages"].prepare(context, action="delete", filter={"parent_id": home.pk})


def test_bulk_move_keeps_child_pages_under_their_selected_parent(superuser, home, context_for):
    hub = home.add_child(instance=Page(title="Hub", slug="hub"))
    section = hub.add_child(instance=Page(title="Section", slug="section"))
    child = section.add_child(instance=Page(title="Child", slug="child"))
    target = hub.add_child(instance=Page(title="Target", slug="target"))
    prepared, _result = run(
        context_for(superuser), "bulk_pages", action="move", ids=[section.pk, child.pk], new_parent_id=target.pk
    )
    assert prepared.state["ids"] == [section.pk]  # the child moves with its parent
    assert Page.objects.get(pk=section.pk).get_parent().pk == target.pk
    assert Page.objects.get(pk=child.pk).get_parent().pk == section.pk
    assert not any(Page.find_problems())


def test_bulk_stale_list_fails(superuser, news, context_for):
    context = context_for(superuser)
    tool = all_tools()["bulk_pages"]
    arguments = {"action": "unpublish", "ids": [news[0].pk, news[1].pk]}
    prepared = tool.prepare(context, **arguments)
    news[1].unpublish()
    with pytest.raises(ToolError, match="can no longer be changed"):
        tool.apply(context, arguments, prepared.state)


def test_bulk_delete_refuses_child_pages_added_after_the_card(superuser, news_index, news, context_for):
    context = context_for(superuser)
    tool = all_tools()["bulk_pages"]
    arguments = {"action": "delete", "ids": [news_index.pk]}
    prepared = tool.prepare(context, **arguments)
    assert prepared.confirm_count == 4
    news_index.add_child(instance=NewsPage(title="Late", date=datetime.date(2026, 1, 1), intro="x"))
    with pytest.raises(ToolError, match="changed since"):
        tool.apply(context, arguments, prepared.state)
    assert NewsPage.objects.count() == 4


def test_bulk_publish_refuses_content_edited_after_the_card(superuser, news, context_for):
    context = context_for(superuser)
    tool = all_tools()["bulk_pages"]
    arguments = {"action": "publish", "ids": [news[2].pk]}
    prepared = tool.prepare(context, **arguments)
    page = NewsPage.objects.get(pk=news[2].pk)
    page.intro = "Edited later by someone else"
    page.save_revision()
    with pytest.raises(ToolError, match="changed since"):
        tool.apply(context, arguments, prepared.state)
    assert not NewsPage.objects.get(pk=news[2].pk).live


def test_bulk_users_skip_yourself_and_superusers(superuser, editor, context_for, django_user_model):
    manager = django_user_model.objects.create_user("manager", "m@example.com", "pw")
    manager.user_permissions.add(*Permission.objects.filter(codename__in=["change_user", "access_admin"]))
    manager = django_user_model.objects.get(pk=manager.pk)
    prepared = all_tools()["bulk_users"].prepare(context_for(manager), action="deactivate", filter={"active": True})
    assert prepared.state["ids"] == [editor.pk]
    skipped = next(row for row in prepared.rows if row["label"] == "Skipped")["value"]
    assert "that's you" in skipped and "a superuser" in skipped


def test_bulk_snippets_publish(superuser, context_for):
    context = context_for(superuser)
    for name in ("A", "B"):
        person = Person(name=name, live=False)
        person.save()
        person.save_revision()
    run(
        context,
        "bulk_snippets",
        model="testapp.Person",
        action="publish",
        filter={"query": ""},
        ids=[p.pk for p in Person.objects.all()],
    )
    assert Person.objects.filter(live=True).count() == 2


def test_bulk_snippets_publish_a_draft_without_revisions(superuser, context_for):
    person = Person(name="Imported", live=False)
    person.save()  # e.g. from a fixture: no revision yet
    run(context_for(superuser), "bulk_snippets", model="testapp.Person", action="publish", ids=[person.pk])
    person.refresh_from_db()
    assert person.live and person.live_revision is not None


def test_bulk_snippets_skip_snippets_locked_by_someone_else(superuser, django_user_model, context_for):
    manager = django_user_model.objects.create_user("pm", "pm@example.com", "pw")
    manager.user_permissions.add(*Permission.objects.filter(codename__in=["change_person", "publish_person"]))
    manager = django_user_model.objects.get(pk=manager.pk)
    locked, free = Person(name="Locked", live=False), Person(name="Free", live=False)
    for person in (locked, free):
        person.save()
        person.save_revision(user=superuser)
    locked.locked, locked.locked_by, locked.locked_at = True, superuser, datetime.datetime.now(tz=datetime.UTC)
    locked.save()
    prepared, _result = run(
        context_for(manager), "bulk_snippets", model="testapp.Person", action="publish", ids=[locked.pk, free.pk]
    )
    assert "Locked (locked)" in str(prepared.rows)
    locked.refresh_from_db()
    free.refresh_from_db()
    assert free.live and not locked.live


def test_bulk_media_lists_only_items_the_user_can_see(django_user_model, home, context_for):
    root = Collection.get_first_root_node()
    public, board = root.add_child(name="Public"), root.add_child(name="Board")
    get_image_model().objects.create(title="Public picture", file=get_test_image_file(), collection=public)
    get_image_model().objects.create(title="Secret plan", file=get_test_image_file(), collection=board)
    group = Group.objects.create(name="Public images")
    for codename in ("change_image", "choose_image"):
        GroupCollectionPermission.objects.create(
            group=group, collection=public, permission=Permission.objects.get(codename=codename)
        )
    user = django_user_model.objects.create_user("img", "i@example.com", "pw")
    user.groups.add(group)
    prepared = all_tools()["bulk_media"].prepare(
        context_for(user), kind="image", action="add_tags", tags=["x"], filter={"query": "p"}
    )
    assert "Public picture" in str(prepared.rows)
    assert "Secret plan" not in str(prepared.rows)


# --- autotranslate -------------------------------------------------------------------------------


def test_translate_page(superuser, home, news_index, news, context_for):
    arabic = Locale.objects.create(language_code="ar")
    context = context_for(superuser)
    page = news[0]
    with pytest.raises(ToolError, match="has no Arabic version yet"):
        all_tools()["translate_page"].prepare(context, page_id=page.pk)
    # What WAGTAILSIMPLETRANSLATION_SYNC_PAGE_TREE does in the admin.
    home.copy_for_translation(arabic, alias=True)
    news_index.copy_for_translation(arabic, alias=True)
    prepared = all_tools()["translate_page"].prepare(context, page_id=page.pk)
    assert prepared.rows[1]["value"] == "Create the translation"
    result = all_tools()["translate_page"].apply(context, {"page_id": page.pk, "publish": False}, prepared.state)
    translation = page.get_translation(arabic)
    assert translation.title  # the dummy engine's output
    assert "Arabic" in result["summary"] and "failed" not in result["summary"]
    with pytest.raises(ToolError, match="Only published pages"):
        all_tools()["translate_page"].prepare(context, page_id=news[2].pk)  # a draft
    with pytest.raises(ToolError, match="Can't translate into"):
        all_tools()["translate_page"].prepare(context, page_id=page.pk, locales=["fr"])


def test_translate_page_publishes_only_where_the_user_may_publish(
    django_user_model, superuser, home, news_index, news, context_for
):
    arabic = Locale.objects.create(language_code="ar")
    home.copy_for_translation(arabic, alias=True)
    news_index.copy_for_translation(arabic, alias=True)
    group = Group.objects.create(name="English news publishers")
    for codename in ("add_page", "change_page", "publish_page"):
        GroupPagePermission.objects.create(
            group=group, page=news_index, permission=Permission.objects.get(codename=codename)
        )
    user = django_user_model.objects.create_user("publisher", "p@example.com", "pw")
    user.groups.add(group)
    tool, page = all_tools()["translate_page"], news[0]
    with pytest.raises(ToolError, match="may not publish in the Arabic pages"):
        tool.prepare(context_for(user), page_id=page.pk, publish=True)
    tool.prepare(context_for(user), page_id=page.pk, publish=False)  # as the Auto-translate button allows
    # A translation locked by someone else is left alone, even by a superuser.
    translation = page.copy_for_translation(arabic)
    translation.save_revision(user=superuser).publish()
    other = django_user_model.objects.create_superuser("other", "o@example.com", "pw")
    translation.locked, translation.locked_by = True, other
    translation.save(update_fields=["locked", "locked_by"])
    with pytest.raises(ToolError, match="Arabic translation is locked"):
        tool.prepare(context_for(superuser), page_id=page.pk)


def test_translate_snippet_needs_add_and_publish_permission(django_user_model, home, context_for):
    from wagtail_agent.tools import translate  # noqa: PLC0415

    user = django_user_model.objects.create_user("changer", "c@example.com", "pw")
    user.user_permissions.add(Permission.objects.get(codename="change_person"))
    user = django_user_model.objects.get(pk=user.pk)
    person = Person.objects.create(name="A")
    service, conf = mock.Mock(), mock.Mock()
    service.is_source.return_value = True
    conf.snippet_models.return_value = [Person]
    conf.is_object_excluded.return_value = False
    translation = mock.Mock()
    with (
        mock.patch.object(translate, "_service", return_value=(service, conf)),
        mock.patch.object(translate, "_targets", return_value=[mock.Mock()]),
        mock.patch.object(Person, "get_translation_or_none", lambda self, locale: translation, create=True),
    ):
        tool, arguments = all_tools()["translate_snippet"], {"model": "testapp.Person", "id": person.pk}
        with pytest.raises(ToolError, match="may not publish"):
            tool.prepare(context_for(user), **arguments, publish=True)
        tool.apply(context_for(user), arguments, tool.prepare(context_for(user), **arguments).state)
        assert service.translate_object.call_args.kwargs["publish"] is False
        translation = None
        with pytest.raises(ToolError, match="may not add"):
            tool.prepare(context_for(user), **arguments)


def test_translate_needs_publish_permission(editor, news, context_for):
    Locale.objects.create(language_code="ar")
    assert "translate_page" not in {n for n, t in all_tools().items() if t.is_available(context_for(editor))}


def _arabic_tree(home, news_index):
    arabic = Locale.objects.create(language_code="ar")
    home.copy_for_translation(arabic, alias=True)
    news_index.copy_for_translation(arabic, alias=True)
    return arabic


def test_the_translation_cap_covers_all_translations_of_a_card(
    superuser, home, news_index, news, context_for, monkeypatch
):
    from wagtail_agent.agent import proposals

    _arabic_tree(home, news_index)
    monkeypatch.setattr(proposals, "MAX_TRANSLATIONS", 1)
    context = context_for(superuser)
    calls = [{"id": f"t{p.pk}", "name": "translate_page", "arguments": {"page_id": p.pk}} for p in news[:2]]
    assert card(context, *calls) is None  # 2 translations in all: no card
    assert context.conversation.messages.filter(role="tool", content__contains="at most 1 can run").count() == 2


def test_a_translation_that_fails_everywhere_fails_the_card(superuser, home, news_index, news, context_for):
    from wagtail_agent.agent import proposals

    arabic = _arabic_tree(home, news_index)
    context = context_for(superuser)
    proposal = card(context, {"id": "t", "name": "translate_page", "arguments": {"page_id": news[0].pk}})
    with mock.patch("wagtail_autotranslate.service._translate", side_effect=RuntimeError("engine quota exceeded")):
        proposal = proposals.apply(context, proposal.pk)
    assert proposal.status == Proposal.Status.FAILED
    assert "engine quota exceeded" in proposal.result["error"]
    assert AuditEntry.objects.get(tool="translate_page").ok is False
    assert news[0].get_translation_or_none(arabic) is None


def test_a_partly_failed_translation_says_so():
    from wagtail_agent.tools.translate import _summary

    done, failed = mock.Mock(status="done", message=""), mock.Mock(status="failed", message="quota")
    english, arabic = mock.Mock(), mock.Mock()
    english.get_display_name.return_value, arabic.get_display_name.return_value = "English", "Arabic"
    summary = _summary("Fair", [(english, done), (arabic, failed)])
    assert summary.startswith("Translated “Fair”, but not into every language:")
    assert "Arabic: failed (quota)" in summary


def test_translate_tools_need_a_recent_autotranslate(superuser, context_for):
    from importlib import metadata

    from wagtail_agent.tools import translate

    translate._recent_enough.cache_clear()
    try:
        with mock.patch.object(metadata, "version", return_value="0.2.9"):
            assert translate.installed() is False
            assert not all_tools()["translate_page"].is_available(context_for(superuser))
        translate._recent_enough.cache_clear()
        with mock.patch.object(metadata, "version", return_value="0.10.0rc1"):
            assert translate.installed() is True
    finally:
        translate._recent_enough.cache_clear()
