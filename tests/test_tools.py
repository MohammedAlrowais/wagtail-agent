import pytest
from django.contrib.auth.models import Group
from django.contrib.auth.models import Permission
from wagtail import hooks
from wagtail.models import Collection
from wagtail.models import GroupCollectionPermission
from wagtail.models import Page
from wagtail.models import Site

from tests.testapp.models import Category
from tests.testapp.models import HomePage
from tests.testapp.models import NewsIndexPage
from tests.testapp.models import NewsPage
from wagtail_agent.tools import Tool
from wagtail_agent.tools import ToolError
from wagtail_agent.tools import all_tools
from wagtail_agent.tools import available_tools
from wagtail_agent.tools.schema import describe_model
from wagtail_agent.tools.validate import validate


def run(context, name, **arguments):
    return all_tools()[name].run(context, **arguments)


def test_describe_news_page_matches_the_admin_form(db):
    info = describe_model(NewsPage)
    fields = {f["name"]: f for f in info["fields"]}
    assert info["kind"] == "page"
    assert {"title", "slug", "date", "intro", "category", "body", "content"} <= set(fields)
    assert fields["intro"] == {
        "name": "intro",
        "label": "intro",
        "required": True,
        "help": "One sentence shown in lists.",
        "type": "text",
        "max_length": 120,
    }
    assert fields["body"]["features"] == ["h2", "bold", "italic", "link", "ol", "ul"]
    assert fields["category"]["to"] == "testapp.Category"
    card = fields["content"]["blocks"]["card"]
    assert card["type"] == "struct"
    assert card["fields"]["heading"]["max_length"] == 40
    assert card["fields"]["text"]["features"] == ["bold", "link"]
    assert card["fields"]["image"]["type"] == "image id"
    assert fields["content"]["blocks"]["bullets"]["item"]["type"] == "text"
    assert info["child_items"][0]["name"] == "faqs"
    assert [f["name"] for f in info["child_items"][0]["item_fields"]] == ["question", "answer"]
    assert info["allowed_parent_types"] == ["testapp.NewsIndexPage"]


def test_search_pages(superuser, news, context_for):
    context = context_for(superuser)
    result = run(context, "search_pages", query="fair")
    assert [p["title"] for p in result["pages"]] == ["Book fair opens"]
    assert result["pages"][0]["edit_url"].endswith(f"/pages/{news[0].pk}/edit/")

    drafts = run(context, "search_pages", status="draft")
    assert [p["title"] for p in drafts["pages"]] == ["Poetry night"]

    children = run(context, "search_pages", parent_id=news[0].get_parent().pk)
    assert children["total"] == 3

    typed = run(context, "search_pages", page_type="testapp.newspage")
    assert typed["total"] == 3
    with pytest.raises(ToolError):
        run(context, "search_pages", page_type="nope.Nope")


def test_pages_are_limited_to_what_the_user_can_explore(editor, outsider, news, context_for):
    assert run(context_for(editor), "search_pages", query="fair")["total"] == 1
    assert run(context_for(outsider), "search_pages")["total"] == 0
    with pytest.raises(ToolError):
        run(context_for(outsider), "get_page", page_id=news[0].pk)


def test_get_page_reads_the_latest_draft(superuser, news, context_for):
    page = news[0]
    page.intro = "A newer, unpublished intro"
    page.save_revision()
    result = run(context_for(superuser), "get_page", page_id=page.pk)
    assert result["fields"]["intro"] == "A newer, unpublished intro"
    assert result["fields"]["date"] == "2026-12-01"
    assert result["you_can"]["publish"] is True
    assert result["has_unpublished_changes"] is True


def test_parent_filter_does_not_tell_hidden_pages_from_missing_ones(editor, home, news_index, context_for):
    hidden = home.add_child(instance=NewsPage(title="Hidden", slug="hidden", date="2026-12-01", intro="x"))
    for page_id in (hidden.pk, 999999):
        with pytest.raises(ToolError, match=f"No page with id {page_id} that you can see"):
            run(context_for(editor), "search_pages", parent_id=page_id)
    assert run(context_for(editor), "search_pages", parent_id=news_index.pk)["total"] == 0


def test_drafts_and_history_need_edit_or_publish_permission(editor, home, news_index, context_for):
    home.search_description = "SECRET draft description"
    home.save_revision()
    result = run(context_for(editor), "get_page", page_id=home.pk)
    assert result["you_can"]["edit"] is False
    assert result["fields"]["search_description"] == ""
    with pytest.raises(ToolError, match="may not see the history"):
        run(context_for(editor), "get_page_history", page_id=home.pk)


def test_editor_sees_only_the_tools_they_may_use(editor, superuser, context_for):
    editor_tools = set(available_tools(context_for(editor)))
    assert {"search_pages", "get_page", "describe_model", "get_site_overview"} <= editor_tools
    assert not editor_tools & {"list_users", "list_groups", "list_snippet_types", "search_images"}
    assert {"list_users", "list_groups", "list_snippet_types", "search_images"} <= set(
        available_tools(context_for(superuser))
    )


def test_users_groups_and_snippets(superuser, editor, context_for):
    context = context_for(superuser)
    users = run(context, "list_users", query="edit")
    assert users["users"][0]["groups"] == ["News editors"]
    groups = run(context, "list_groups")["groups"]
    editors = next(g for g in groups if g["name"] == "News editors")
    assert editors["page_permissions"] == {
        f"News (id {editor.groups.get().page_permissions.get(permission__codename='add_page').page_id})": [
            "add_page",
            "change_page",
        ]
    }
    Category.objects.create(name="Culture", slug="culture")
    assert run(context, "search_snippets", model="testapp.Category", query="cult")["items"][0]["title"] == "Culture"
    with pytest.raises(ToolError):
        run(context_for(editor), "describe_model", model="testapp.Category")


def test_list_groups_tells_collections_with_the_same_name_apart(superuser, context_for):
    root = Collection.get_first_root_node()
    photos = root.add_child(name="Photos")
    sub_photos = root.add_child(name="Sub").add_child(name="Photos")
    group = Group.objects.create(name="G")
    for collection, codename in ((photos, "add_image"), (sub_photos, "add_document")):
        GroupCollectionPermission.objects.create(
            group=group, collection=collection, permission=Permission.objects.get(codename=codename)
        )
    groups = run(context_for(superuser), "list_groups")["groups"]
    assert next(g for g in groups if g["name"] == "G")["collection_permissions"] == {
        f"Photos (id {photos.pk})": ["add_image"],
        f"Photos (id {sub_photos.pk})": ["add_document"],
    }


def test_site_overview(superuser, news, context_for):
    result = run(context_for(superuser), "get_site_overview")
    assert result["sites"][0]["home_page"]["title"] == "Home"
    counts = {t["model"]: t["pages"] for t in result["page_types"]}
    assert counts["testapp.NewsPage"] == 3


def test_site_overview_lists_only_sites_the_user_can_explore(superuser, editor, home, context_for):
    as_editor, as_superuser = context_for(editor), context_for(superuser)
    intranet = Page.objects.get(depth=1).add_child(instance=HomePage(title="Intranet home", slug="intranet"))
    Site.objects.create(hostname="intranet.internal", root_page=intranet, site_name="Intranet")
    names = [s["name"] for s in run(as_editor, "get_site_overview")["sites"]]
    assert names == ["Test site"]
    names = [s["name"] for s in run(as_superuser, "get_site_overview")["sites"]]
    assert names == ["Test site", "Intranet"]


def test_validate():
    schema = all_tools()["search_pages"].input_schema
    assert validate(schema, {"query": "x", "limit": 5}) == []
    assert validate(schema, {"limit": "5"}) == ["arguments.limit must be integer"]
    assert validate(schema, {"limit": 500}) == ["arguments.limit must be at most 50"]
    assert validate(schema, {"status": "gone"}) == [
        "arguments.status must be one of ['any', 'live', 'draft', 'live_with_changes']"
    ]
    assert validate(schema, {"colour": "red"}) == ["arguments.colour is not an accepted argument"]
    assert validate({"type": "object", "required": ["a"]}, {}) == ["arguments.a is required"]


def test_projects_can_add_tools(superuser, context_for):
    class Echo(Tool):
        name = "echo"
        description = "Echo"

        def run(self, context):
            return {"user": context.user.get_username()}

    with hooks.register_temporarily("register_agent_tools", lambda: [Echo]):
        tools = available_tools(context_for(superuser))
        assert tools["echo"].run(context_for(superuser)) == {"user": "admin"}
    assert "echo" not in all_tools()


def test_search_looks_only_among_pages_the_user_can_see(editor, home, news_index):
    from wagtail.permission_policies.pages import PagePermissionPolicy

    from wagtail_agent.tools.read import _search_ids

    mine = news_index.add_child(instance=NewsPage(title="Mine", slug="mine", date="2026-12-01", intro="a zebra"))
    others = home.add_child(instance=NewsIndexPage(title="Archive", slug="archive"))
    for i in range(3):
        others.add_child(instance=NewsPage(title=f"Zebra {i}", slug=f"z{i}", date="2026-12-01", intro="zebra"))
    visible = PagePermissionPolicy().explorable_instances(editor).filter(locale__language_code="en")
    assert _search_ids(visible, "zebra", most=1) == [mine.pk]


# --- the models a project lets the agent use --------------------------------------------------


def _refused(context, name, **arguments):
    with pytest.raises(ToolError):
        all_tools()[name].prepare(context, **arguments)


def test_excluded_page_types_are_invisible_and_unusable(settings, superuser, home, news_index, news, context_for):
    from wagtail.models import Locale

    settings.WAGTAIL_AGENT = {"PROVIDER": "scripted", "EXCLUDE_MODELS": ["testapp.newspage"]}
    context, page = context_for(superuser), news[0]
    assert "testapp.NewsPage" not in [t["model"] for t in run(context, "get_site_overview")["page_types"]]
    assert run(context, "describe_model", model="testapp.NewsIndexPage")["allowed_child_types"] == []
    with pytest.raises(ToolError):
        run(context, "describe_model", model="testapp.NewsPage")
    assert run(context, "search_pages", query="fair")["total"] == 0
    assert run(context, "search_pages", parent_id=news_index.pk)["total"] == 0
    with pytest.raises(ToolError):
        run(context, "search_pages", page_type="testapp.NewsPage")
    with pytest.raises(ToolError):
        run(context, "get_page", page_id=page.pk)
    with pytest.raises(ToolError):
        run(context, "get_page_history", page_id=page.pk)
    _refused(context, "create_page", page_type="testapp.NewsPage", fields={"title": "New"})
    _refused(context, "edit_page", page_id=page.pk, fields={"title": "Changed"})
    _refused(context, "publish_page", page_id=page.pk)
    _refused(context, "move_page", page_id=page.pk, new_parent_id=news_index.pk)
    _refused(context, "delete_page", page_id=page.pk)
    _refused(context, "bulk_pages", action="unpublish", ids=[p.pk for p in news])
    # Pages above them can't take them along either.
    with pytest.raises(ToolError, match="may not use"):
        all_tools()["delete_page"].prepare(context, page_id=news_index.pk)
    with pytest.raises(ToolError, match="may not use"):
        all_tools()["copy_page"].prepare(context, page_id=news_index.pk, new_title="Copy", include_children=True)
    Locale.objects.create(language_code="ar")
    _refused(context, "translate_page", page_id=page.pk)


def test_excluded_snippet_types_are_invisible_and_unusable(settings, superuser, context_for):
    settings.WAGTAIL_AGENT = {"PROVIDER": "scripted", "EXCLUDE_MODELS": ["testapp.Category"]}
    context = context_for(superuser)
    category = Category.objects.create(name="Culture", slug="culture")
    assert "testapp.Category" not in [m["model"] for m in run(context, "list_snippet_types")["models"]]
    for name, arguments in [
        ("describe_model", {"model": "testapp.Category"}),
        ("search_snippets", {"model": "testapp.Category"}),
        ("get_snippet", {"model": "testapp.Category", "id": category.pk}),
    ]:
        with pytest.raises(ToolError):
            run(context, name, **arguments)
    _refused(context, "create_snippet", model="testapp.Category", fields={"name": "Art", "slug": "art"})
    _refused(context, "edit_snippet", model="testapp.Category", id=category.pk, fields={"name": "Art"})
    _refused(context, "delete_snippet", model="testapp.Category", id=category.pk)
    _refused(context, "bulk_snippets", model="testapp.Category", action="delete", ids=[category.pk])
    assert Category.objects.count() == 1


def test_include_models_keeps_every_other_type_away(settings, superuser, home, news_index, news, context_for):
    settings.WAGTAIL_AGENT = {"PROVIDER": "scripted", "INCLUDE_MODELS": ["testapp.HomePage", "testapp.NewsIndexPage"]}
    context = context_for(superuser)
    types = [t["model"] for t in run(context, "get_site_overview")["page_types"]]
    assert sorted(types) == ["testapp.HomePage", "testapp.NewsIndexPage"]
    assert run(context, "search_pages")["total"] == 2  # home and news, not the news items
    assert not any(name == "list_snippet_types" for name in available_tools(context))


def test_model_instructions_come_with_the_fields(settings, superuser, context_for):
    settings.WAGTAIL_AGENT = {
        "PROVIDER": "scripted",
        "MODEL_INSTRUCTIONS": {"testapp.newspage": "Keep the intro under 30 words."},
    }
    context = context_for(superuser)
    assert run(context, "describe_model", model="testapp.NewsPage")["instructions"] == "Keep the intro under 30 words."
    assert "instructions" not in run(context, "describe_model", model="testapp.NewsIndexPage")
