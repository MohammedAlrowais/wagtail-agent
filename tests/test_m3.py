import base64
import io
from datetime import timedelta
from unittest import mock

import pytest
from django.contrib.auth.models import Group
from django.contrib.auth.models import Permission
from django.core import mail
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import call_command
from django.urls import reverse
from django.utils import timezone
from PIL import Image as PILImage
from wagtail.contrib.redirects.models import Redirect
from wagtail.documents import get_document_model
from wagtail.images import get_image_model
from wagtail.models import Collection
from wagtail.models import GroupApprovalTask
from wagtail.models import GroupCollectionPermission
from wagtail.models import GroupPagePermission
from wagtail.models import Site

from tests.testapp.models import Category
from tests.testapp.models import NewsPage
from tests.testapp.models import Person
from wagtail_agent.agent import proposals
from wagtail_agent.agent import run_turn
from wagtail_agent.agent import uploads
from wagtail_agent.agent.history import build_history
from wagtail_agent.models import AgentUpload
from wagtail_agent.models import Conversation
from wagtail_agent.models import Proposal
from wagtail_agent.providers import scripted
from wagtail_agent.providers.claude import to_claude
from wagtail_agent.tools import ToolError
from wagtail_agent.tools import all_tools


def png(name="photo.png", size=(64, 48)):
    out = io.BytesIO()
    PILImage.new("RGB", size, "teal").save(out, format="PNG")
    return SimpleUploadedFile(name, out.getvalue(), content_type="image/png")


def run(context, tool_name, /, **arguments):
    """Prepare and apply one write tool, like a one-action card."""
    tool = all_tools()[tool_name]
    prepared = tool.prepare(context, **arguments)
    return prepared, tool.apply(context, arguments, prepared.state)


def card(context, *calls):
    scripted.SCRIPT[:] = [{"tool_calls": list(calls)}, {"text": "Card ready."}]
    list(run_turn(context, "Do it"))
    return Proposal.objects.filter(conversation=context.conversation).last()


# --- uploads ---------------------------------------------------------------------------------


def test_uploads_are_checked_and_kept(client, editor, home):
    client.force_login(editor)
    response = client.post(
        reverse("wagtail_agent_upload"),
        {
            "files": [
                png(),
                SimpleUploadedFile("notes.pdf", b"%PDF-1.4"),
                SimpleUploadedFile("evil.png", b"not an image"),
            ]
        },
    )
    data = response.json()
    assert [u["kind"] for u in data["uploads"]] == ["image", "document"]
    assert data["errors"][0]["name"] == "evil.png"
    image = AgentUpload.objects.get(kind="image")
    assert (image.width, image.height, image.user) == (64, 48, editor)
    # Only the owner can open it.
    assert client.get(reverse("wagtail_agent_upload_file", args=[image.pk])).status_code == 200
    client.logout()
    client.force_login(type(editor).objects.create_superuser("other", "o@example.com", "pw"))
    assert client.get(reverse("wagtail_agent_upload_file", args=[image.pk])).status_code == 404


def test_long_names_keep_their_extension(editor):
    upload = uploads.save_upload(editor, png("x" * 250 + ".png"))
    assert (upload.kind, upload.width, len(upload.name)) == ("image", 64, 200)
    assert upload.name.endswith("x.png")


def test_names_with_a_long_extension_are_kept(client, editor, home):
    client.force_login(editor)
    name = "a." + "b" * 120
    response = client.post(reverse("wagtail_agent_upload"), {"files": [SimpleUploadedFile(name, b"data")]})
    assert response.status_code == 200
    assert response.json()["uploads"][0]["name"] == name
    upload = AgentUpload.objects.get()
    assert upload.file.read() == b"data"


def test_files_over_the_limit_are_reported(client, editor, home):
    client.force_login(editor)
    files = [SimpleUploadedFile(f"note{i}.txt", b"hi") for i in range(12)]
    data = client.post(reverse("wagtail_agent_upload"), {"files": files}).json()
    assert len(data["uploads"]) == 10
    assert [e["name"] for e in data["errors"]] == ["note10.txt", "note11.txt"]
    assert "Only 10 files" in data["errors"][0]["error"]


def test_downloads_keep_their_file_name(client, editor, home):
    client.force_login(editor)
    upload = uploads.save_upload(editor, SimpleUploadedFile("Annual report “2026”.pdf", b"%PDF-1.4"))
    response = client.get(reverse("wagtail_agent_upload_file", args=[upload.pk]))
    assert response["Content-Disposition"].startswith("attachment;")
    assert "filename*=utf-8''Annual%20report%20%E2%80%9C2026%E2%80%9D.pdf" in response["Content-Disposition"]
    image = uploads.save_upload(editor, png())
    response = client.get(reverse("wagtail_agent_upload_file", args=[image.pk]))
    assert response["Content-Disposition"] == 'inline; filename="photo.png"'


def test_document_types_follow_wagtaildocs_extensions(editor, settings):
    settings.WAGTAILDOCS_EXTENSIONS = ["pdf"]
    with pytest.raises(Exception, match="allowed file types"):
        uploads.save_upload(editor, SimpleUploadedFile("run.exe", b"MZ"))


def test_cleanup_deletes_old_uploads_and_their_files(editor):
    upload = uploads.save_upload(editor, png())
    path = upload.file.path
    AgentUpload.objects.filter(pk=upload.pk).update(created_at=timezone.now() - timedelta(hours=30))
    call_command("wagtail_agent_cleanup", stdout=io.StringIO())
    assert not AgentUpload.objects.exists()
    import os

    assert not os.path.exists(path)


def test_cleanup_keeps_uploads_a_waiting_card_uses(superuser, news, context_for):
    context = context_for(superuser)
    used = uploads.save_upload(superuser, png())
    uploads.save_upload(superuser, png())  # not used by any card
    proposal = card(context, {"name": "create_image", "arguments": {"upload": f"upload:{used.pk}", "title": "Fair"}})
    AgentUpload.objects.update(created_at=timezone.now() - timedelta(hours=30))
    call_command("wagtail_agent_cleanup", stdout=io.StringIO())
    assert list(AgentUpload.objects.values_list("pk", flat=True)) == [used.pk]
    assert proposals.apply(context, proposal.pk).status == "confirmed"


def test_attached_images_are_shown_to_the_model(client, superuser, home, settings):
    client.force_login(superuser)
    upload_id = client.post(reverse("wagtail_agent_upload"), {"files": [png()]}).json()["uploads"][0]["id"]
    scripted.SCRIPT[:] = [{"text": "A teal square."}]
    body = b"".join(
        client.post(
            reverse("wagtail_agent_send"), {"message": "What is this?", "attachments": upload_id}
        ).streaming_content
    )
    assert b"teal" in body
    sent = scripted.CALLS[0]["messages"][-1]
    assert f"upload:{upload_id} (image “photo.png” 64×48)" in sent["content"]
    assert sent["images"][0]["media_type"] == "image/jpeg"
    claude = to_claude([sent], "claude-opus-5-5")[0]["content"]
    assert [b["type"] for b in claude] == ["image", "text"]

    settings.WAGTAIL_AGENT = {"PROVIDER": "scripted", "SEND_IMAGES_TO_MODEL": False}
    history = build_history(Conversation.objects.get())
    assert "images" not in history[0]


def test_transparent_images_are_shown_to_the_model_on_white(editor):
    logo = PILImage.new("RGBA", (200, 100), (0, 0, 0, 0))
    logo.paste((0, 0, 0, 255), (50, 25, 150, 75))  # a black logo on a transparent background
    out = io.BytesIO()
    logo.save(out, format="PNG")
    upload = uploads.save_upload(editor, SimpleUploadedFile("logo.png", out.getvalue()))
    _media_type, data = uploads.model_image(upload)
    seen = PILImage.open(io.BytesIO(base64.b64decode(data))).convert("L")
    assert seen.getpixel((5, 5)) > 240 and seen.getpixel((100, 50)) < 15


def test_someone_elses_upload_cannot_be_attached(client, editor, superuser, home):
    upload = uploads.save_upload(superuser, png())
    client.force_login(editor)
    response = client.post(reverse("wagtail_agent_send"), {"message": "hi", "attachments": upload.pk})
    assert response.status_code == 400


def test_a_file_sent_in_one_conversation_stays_there(client, editor, home):
    client.force_login(editor)
    upload = uploads.save_upload(editor, SimpleUploadedFile("notes.txt", b"hello"))
    scripted.SCRIPT[:] = [{"text": "a"}, {"text": "b"}]
    b"".join(client.post(reverse("wagtail_agent_send"), {"message": "first", "attachments": upload.pk}))
    first = Conversation.objects.get()
    response = client.post(reverse("wagtail_agent_send"), {"message": "second", "attachments": upload.pk})
    assert response.status_code == 400
    assert Conversation.objects.count() == 1
    response = client.post(
        reverse("wagtail_agent_send"), {"message": "again", "conversation": first.pk, "attachments": upload.pk}
    )
    assert response.status_code == 200
    b"".join(response.streaming_content)
    assert b"notes.txt" in client.get(reverse("wagtail_agent_messages", args=[first.pk])).content


# --- images, documents, collections -----------------------------------------------------------


def test_upload_becomes_an_image_and_is_used_on_a_page_in_one_card(superuser, news, context_for):
    context = context_for(superuser)
    upload = uploads.save_upload(superuser, png("fair.png"))
    ref = f"upload:{upload.pk}"
    edit = {
        "name": "edit_page",
        "arguments": {
            "page_id": news[0].pk,
            "fields": {"content": [{"type": "card", "value": {"heading": "Hi", "text": "<p>x</p>", "image": ref}}]},
        },
    }
    create = {
        "name": "create_image",
        "arguments": {"upload": ref, "title": "Book fair", "description": "People at the fair", "tags": ["fair"]},
    }
    proposal = card(context, edit, create)
    assert [a["tool"] for a in proposal.actions] == ["create_image", "edit_page"]  # files first
    assert proposal.actions[0]["image_url"].endswith(f"/uploads/{upload.pk}/")
    assert not get_image_model().objects.exists()  # preparing wrote nothing

    proposal = proposals.apply(context, proposal.pk)
    assert proposal.status == "confirmed", proposal.result
    image = get_image_model().objects.get()
    assert (image.title, image.description, image.collection.name) == ("Book fair", "People at the fair", "AI uploads")
    assert [t.name for t in image.tags.all()] == ["fair"]
    assert image.width == 64
    draft = NewsPage.objects.get(pk=news[0].pk).get_latest_revision_as_object()
    assert draft.content[0].value["image"].pk == image.pk


def test_using_an_upload_without_saving_it_fails_on_confirm(superuser, news, context_for):
    context = context_for(superuser)
    upload = uploads.save_upload(superuser, png())
    edit = {
        "name": "edit_page",
        "arguments": {
            "page_id": news[0].pk,
            "fields": {
                "content": [
                    {"type": "card", "value": {"heading": "Hi", "text": "<p>x</p>", "image": f"upload:{upload.pk}"}}
                ]
            },
        },
    }
    proposal = proposals.apply(context, card(context, edit).pk)
    assert proposal.status == "failed"
    assert "create_image" in proposal.result["error"]


def test_an_upload_is_added_to_the_library_once(superuser, context_for):
    context = context_for(superuser)
    upload = uploads.save_upload(superuser, png())
    create = {"name": "create_image", "arguments": {"upload": f"upload:{upload.pk}", "title": "Fair"}}
    assert proposals.apply(context, card(context, create).pk).status == "confirmed"
    image = get_image_model().objects.get()
    with pytest.raises(ToolError, match=f"already in the library as image id {image.pk}"):
        all_tools()["create_image"].prepare(context, **create["arguments"])
    image.delete()  # once deleted, it may be added again
    assert all_tools()["create_image"].prepare(context, **create["arguments"])


def test_a_failed_card_leaves_no_copied_files(superuser, news, context_for):
    context = context_for(superuser)
    image_upload = uploads.save_upload(superuser, png("orphan.png"))
    document_upload = uploads.save_upload(superuser, SimpleUploadedFile("orphan.pdf", b"%PDF-1.4"))
    proposal = card(
        context,
        {"name": "create_image", "arguments": {"upload": f"upload:{image_upload.pk}", "title": "Fair"}},
        {"name": "create_document", "arguments": {"upload": f"upload:{document_upload.pk}", "title": "Plan"}},
        {"name": "edit_page", "arguments": {"page_id": news[0].pk, "fields": {"intro": "Changed"}}},
    )
    news[0].save_revision()  # someone else edits the page: the last action fails as stale
    stored = []
    real_save = get_image_model().save

    def save(obj, *args, **kwargs):
        real_save(obj, *args, **kwargs)
        stored.append(obj.file.name)

    with mock.patch.object(get_image_model(), "save", save):
        proposal = proposals.apply(context, proposal.pk)
    assert proposal.status == "failed"
    assert not get_image_model().objects.exists() and not get_document_model().objects.exists()
    storage = image_upload.file.storage
    assert stored and not storage.exists(stored[0])
    assert not [n for n in storage.listdir("documents")[1] if n.startswith("orphan")]
    assert storage.exists(image_upload.file.name)  # the uploads themselves are kept


def test_media_permissions(editor, superuser, context_for):
    upload = uploads.save_upload(editor, png())
    assert "create_image" not in {n for n, t in all_tools().items() if t.is_available(context_for(editor))}
    with pytest.raises(ToolError, match="no upload"):
        all_tools()["create_image"].prepare(context_for(superuser), upload=f"upload:{upload.pk}", title="x")


def test_the_uploads_collection_needs_add_permission_even_when_created_now(editor, context_for):
    events = Collection.get_first_root_node().add_child(name="Events")  # sorts after "AI uploads"
    GroupCollectionPermission.objects.create(
        group=editor.groups.get(), collection=events, permission=Permission.objects.get(codename="add_image")
    )
    upload = uploads.save_upload(editor, png())
    with pytest.raises(ToolError, match="may not add images to the collection “AI uploads”"):
        all_tools()["create_image"].prepare(context_for(editor), upload=f"upload:{upload.pk}", title="x")


def test_a_saved_upload_is_used_only_while_the_user_may_choose_it(editor, context_for):
    root = Collection.get_first_root_node()
    public = root.add_child(name="Public")
    group = editor.groups.get()
    group.permissions.add(Permission.objects.get(codename="add_person"))
    for codename in ("add_image", "choose_image"):
        GroupCollectionPermission.objects.create(
            group=group, collection=public, permission=Permission.objects.get(codename=codename)
        )
    context = context_for(editor)
    upload = uploads.save_upload(editor, png())
    _prepared, result = run(context, "create_image", upload=f"upload:{upload.pk}", title="x", collection_id=public.pk)
    image = get_image_model().objects.get(pk=result["object_id"])
    image.collection = root.add_child(name="Secret")  # moved by an administrator
    image.save()
    context.batch = {}
    with pytest.raises(ToolError, match="may no longer use"):
        all_tools()["create_snippet"].prepare(
            context, model="testapp.Person", fields={"name": "S", "photo": f"upload:{upload.pk}"}
        )


def test_documents_and_edits(superuser, context_for):
    context = context_for(superuser)
    upload = uploads.save_upload(superuser, SimpleUploadedFile("report.pdf", b"%PDF-1.4 report"))
    _prepared, result = run(context, "create_document", upload=f"upload:{upload.pk}", title="Annual report")
    document = get_document_model().objects.get(pk=result["object_id"])
    assert document.file_size > 0
    prepared, _result = run(context, "edit_document", id=document.pk, title="Annual report 2026", tags=["reports"])
    assert prepared.rows[0]["value"] == "Annual report → Annual report 2026"
    document.refresh_from_db()
    assert document.title == "Annual report 2026"


def test_collections(superuser, context_for):
    context = context_for(superuser)
    _prepared, result = run(context, "create_collection", name="Events")
    events = Collection.objects.get(pk=result["object_id"])
    run(context, "rename_collection", collection_id=events.pk, name="Events 2026")
    events.refresh_from_db()
    assert events.name == "Events 2026"
    with pytest.raises(ToolError, match="already has"):
        all_tools()["create_collection"].prepare(context, name="events 2026")


def test_collection_names_are_trimmed_and_unique_among_siblings(superuser, context_for):
    context = context_for(superuser)
    tools = all_tools()
    with pytest.raises(ToolError, match="can't be blank"):
        tools["create_collection"].prepare(context, name=" ")
    _prepared, result = run(context, "create_collection", name=" Photos ")
    assert Collection.objects.get(pk=result["object_id"]).name == "Photos"
    with pytest.raises(ToolError, match="already has"):
        tools["create_collection"].prepare(context, name="Photos ")
    _prepared, result = run(context, "create_collection", name="Docs")
    with pytest.raises(ToolError, match="already has"):
        tools["rename_collection"].prepare(context, collection_id=result["object_id"], name="photos")
    with pytest.raises(ToolError, match="can't be blank"):
        tools["rename_collection"].prepare(context, collection_id=result["object_id"], name="")
    run(context, "rename_collection", collection_id=result["object_id"], name="DOCS")


# --- snippets -------------------------------------------------------------------------------


def test_plain_snippets_save_live_on_confirm(superuser, context_for):
    context = context_for(superuser)
    prepared, _result = run(
        context, "create_snippet", model="testapp.Category", fields={"name": "Culture", "slug": "culture"}
    )
    assert "live as soon as you confirm" in prepared.rows[-1]["value"]
    category = Category.objects.get()
    _prepared, _result = run(context, "edit_snippet", model="testapp.Category", id=category.pk, fields={"name": "Arts"})
    category.refresh_from_db()
    assert category.name == "Arts"


def test_plain_snippet_edits_refuse_stale_cards(superuser, context_for):
    context = context_for(superuser)
    category = Category.objects.create(name="Culture", slug="culture")
    tool = all_tools()["edit_snippet"]
    arguments = {"model": "testapp.Category", "id": category.pk, "fields": {"name": "Arts"}}
    prepared = tool.prepare(context, **arguments)
    Category.objects.filter(pk=category.pk).update(name="Someone else")
    with pytest.raises(ToolError, match="changed by someone else"):
        tool.apply(context, arguments, prepared.state)


def test_snippets_with_drafts(superuser, context_for):
    context = context_for(superuser)
    upload = uploads.save_upload(superuser, png())
    create_image = {"name": "create_image", "arguments": {"upload": f"upload:{upload.pk}", "title": "Sara"}}
    create_person = {
        "name": "create_snippet",
        "arguments": {
            "model": "testapp.Person",
            "fields": {"name": "Sara", "bio": "<p>Poet <b>and</b> editor</p>", "photo": f"upload:{upload.pk}"},
        },
    }
    proposal = proposals.apply(context, card(context, create_person, create_image).pk)
    assert proposal.status == "confirmed", proposal.result
    person = Person.objects.get()
    assert not person.live
    assert person.latest_revision.as_object().photo.title == "Sara"

    _prepared, _result = run(context, "publish_snippet", model="testapp.Person", id=person.pk)
    person.refresh_from_db()
    assert person.live
    run(context, "edit_snippet", model="testapp.Person", id=person.pk, fields={"role": "Poet"})
    person.refresh_from_db()
    assert person.role == ""  # a new draft; the live version is unchanged
    assert person.get_latest_revision_as_object().role == "Poet"


def test_submitting_a_snippet_for_moderation_needs_change_permission(django_user_model, context_for):
    from wagtail_agent.tools import snippets  # noqa: PLC0415

    viewer = django_user_model.objects.create_user("viewer", "v@example.com", "pw")
    viewer.user_permissions.add(Permission.objects.get(codename="view_person"))
    viewer = django_user_model.objects.get(pk=viewer.pk)
    person = Person.objects.create(name="Sara", live=False)
    person.save_revision()
    workflow = mock.Mock()
    # Person has no workflows; pretend it does, with a workflow assigned.
    with (
        mock.patch.object(snippets, "WorkflowMixin", Person.__mro__[1]),
        mock.patch.object(Person, "get_workflow", lambda self: workflow, create=True),
    ):
        tool = all_tools()["publish_snippet"]
        assert not tool.is_available(context_for(viewer))
        with pytest.raises(ToolError, match="can't submit it for moderation"):
            tool.prepare(context_for(viewer), model="testapp.Person", id=person.pk)
    assert not workflow.start.called


def test_snippet_preview(client, superuser, context_for):
    context = context_for(superuser)
    proposal = card(
        context, {"name": "create_snippet", "arguments": {"model": "testapp.Person", "fields": {"name": "Sara"}}}
    )
    client.force_login(superuser)
    response = client.get(reverse("wagtail_agent_preview", args=[proposal.pk, 0]))
    assert response.status_code == 200
    assert b"<h1>Sara</h1>" in response.content
    assert not Person.objects.exists()


# --- users -----------------------------------------------------------------------------------


def test_create_users_sends_invitations_without_passwords(
    superuser, editor, context_for, django_capture_on_commit_callbacks
):
    context = context_for(superuser)
    arguments = {
        "users": [
            {"email": "amal@example.com", "first_name": "Amal", "groups": ["News editors"]},
            {"email": "omar@example.com", "first_name": "Omar"},
        ]
    }
    prepared = all_tools()["create_users"].prepare(context, **arguments)
    assert any("doesn't really send email" in str(w) for w in prepared.warnings)  # locmem in tests
    pending = card(context, {"name": "create_users", "arguments": arguments})
    with django_capture_on_commit_callbacks(execute=True):
        proposal = proposals.apply(context, pending.pk)
    assert proposal.status == "confirmed", proposal.result
    amal = type(superuser).objects.get(email="amal@example.com")
    assert amal.username == "amal"
    assert not amal.has_usable_password()
    assert list(amal.groups.values_list("name", flat=True)) == ["News editors"]
    assert len(mail.outbox) == 2
    assert "/admin/password_reset/confirm/" in mail.outbox[0].body
    assert "has created an account for you" in mail.outbox[0].body
    assert "password" not in str(proposal.actions[0]["arguments"]).lower()


def test_user_rules(superuser, editor, context_for, django_user_model):
    tools = all_tools()
    with pytest.raises(ToolError, match="already exists"):
        tools["create_users"].prepare(context_for(superuser), users=[{"email": "editor@example.com"}])
    with pytest.raises(ToolError, match="not a valid email"):
        tools["create_users"].prepare(context_for(superuser), users=[{"email": "nope"}])
    with pytest.raises(ToolError, match="already exists"):
        tools["edit_user"].prepare(context_for(superuser), user_id=superuser.pk, fields={"email": "EDITOR@example.com"})
    run(context_for(superuser), "edit_user", user_id=editor.pk, fields={"email": "Editor@example.com"})
    with pytest.raises(ToolError, match="yourself"):
        tools["edit_user"].prepare(context_for(superuser), user_id=superuser.pk, fields={"is_active": False})

    # A user manager who isn't a superuser.
    manager = django_user_model.objects.create_user("manager", "m@example.com", "pw")
    manager.user_permissions.add(*Permission.objects.filter(codename__in=["add_user", "change_user", "access_admin"]))
    manager = django_user_model.objects.get(pk=manager.pk)
    with pytest.raises(ToolError, match="only superusers can create superusers"):
        tools["create_users"].prepare(context_for(manager), users=[{"email": "x@example.com", "is_superuser": True}])
    with pytest.raises(ToolError, match="Only superusers can change a superuser"):
        tools["edit_user"].prepare(context_for(manager), user_id=superuser.pk, fields={"first_name": "x"})
    # News editors may edit pages under News; the manager may not, so they can't hand that group out.
    with pytest.raises(ToolError, match="permissions you hold yourself"):
        tools["create_users"].prepare(
            context_for(manager), users=[{"email": "x@example.com", "groups": ["News editors"]}]
        )


def test_edit_user_groups(superuser, editor, context_for):
    Group.objects.create(name="Reviewers")
    run(
        context_for(superuser), "edit_user", user_id=editor.pk, add_groups=["Reviewers"], remove_groups=["News editors"]
    )
    assert list(editor.groups.values_list("name", flat=True)) == ["Reviewers"]


# --- groups -------------------------------------------------------------------------------------


def test_create_and_edit_groups(superuser, news_index, context_for):
    context = context_for(superuser)
    root = Collection.get_first_root_node()
    prepared, result = run(
        context,
        "create_group",
        name="Culture",
        page_permissions=[{"page_id": news_index.pk, "permissions": ["add", "change", "publish"]}],
        collection_permissions=[{"collection_id": root.pk, "kind": "image", "permissions": ["add", "choose"]}],
        model_permissions=["testapp.add_category"],
    )
    group = Group.objects.get(pk=result["object_id"])
    assert GroupPagePermission.objects.filter(group=group).count() == 3
    assert GroupCollectionPermission.objects.filter(group=group).count() == 2
    assert set(group.permissions.values_list("codename", flat=True)) == {"add_category", "access_admin"}
    assert all(row["change"] == "add" for row in prepared.rows[1:])

    prepared, _result = run(
        context,
        "edit_group",
        group_id=group.pk,
        add={"model_permissions": ["testapp.change_category"]},
        remove={"page_permissions": [{"page_id": news_index.pk, "permissions": ["publish"]}]},
    )
    assert [row["change"] for row in prepared.rows] == ["add", "remove"]
    assert not GroupPagePermission.objects.filter(group=group, permission__codename="publish_page").exists()
    assert group.permissions.filter(codename="change_category").exists()


def test_group_names_are_trimmed_and_not_blank(superuser, context_for):
    context = context_for(superuser)
    tools = all_tools()
    with pytest.raises(ToolError, match="can't be blank"):
        tools["create_group"].prepare(context, name="   ")
    _prepared, result = run(context, "create_group", name=" Culture ")
    culture = Group.objects.get(pk=result["object_id"])
    assert culture.name == "Culture"
    with pytest.raises(ToolError, match="already exists"):
        tools["create_group"].prepare(context, name="culture ")
    other = Group.objects.create(name="Other")
    with pytest.raises(ToolError, match="already exists"):
        tools["edit_group"].prepare(context, group_id=other.pk, name=" Culture ")
    with pytest.raises(ToolError, match="can't be blank"):
        tools["edit_group"].prepare(context, group_id=other.pk, name=" ")


def test_cards_without_edit_url_can_be_confirmed(superuser, context_for):
    context = context_for(superuser)
    proposal = card(context, {"name": "create_group", "arguments": {"name": "Culture"}})
    proposal = proposals.apply(context, proposal.pk)
    assert proposal.status == "confirmed", proposal.result
    group = Group.objects.get(name="Culture")
    note = context.conversation.messages.filter(raw__proposal=proposal.pk).last().content
    assert f"id {group.pk}" in note and "edit:" not in note


def test_groups_cannot_grant_what_you_do_not_hold(news_index, context_for, django_user_model):
    manager = django_user_model.objects.create_user("manager", "m@example.com", "pw")
    manager.user_permissions.add(*Permission.objects.filter(codename__in=["add_group", "change_group", "access_admin"]))
    manager = django_user_model.objects.get(pk=manager.pk)
    with pytest.raises(ToolError, match="permissions you hold yourself.*Publish: pages under"):
        all_tools()["create_group"].prepare(
            context_for(manager),
            name="Mine",
            page_permissions=[{"page_id": news_index.pk, "permissions": ["publish"]}],
        )
    with pytest.raises(ToolError, match="not a permission groups can be given"):
        all_tools()["create_group"].prepare(context_for(manager), name="Mine", model_permissions=["nope.not_real"])


def test_user_managers_cannot_join_groups_with_collection_or_approval_powers(home, context_for, django_user_model):
    manager = django_user_model.objects.create_user("manager", "m@example.com", "pw")
    manager.user_permissions.add(*Permission.objects.filter(codename__in=["add_user", "change_user", "access_admin"]))
    manager = django_user_model.objects.get(pk=manager.pk)
    collection_admins = Group.objects.create(name="Collection admins")
    GroupCollectionPermission.objects.create(
        group=collection_admins,
        collection=Collection.get_first_root_node(),
        permission=Permission.objects.get(content_type__app_label="wagtailcore", codename="delete_collection"),
    )
    approvers = Group.objects.create(name="Approvers")
    task = GroupApprovalTask.objects.create(name="Approve")
    task.groups.add(approvers)
    tools = all_tools()
    with pytest.raises(ToolError, match="wagtailcore.delete_collection in “Root”"):
        tools["edit_user"].prepare(context_for(manager), user_id=manager.pk, add_groups=["Collection admins"])
    with pytest.raises(ToolError, match="permissions you hold yourself"):
        tools["create_users"].prepare(
            context_for(manager), users=[{"email": "x@example.com", "groups": ["Collection admins"]}]
        )
    with pytest.raises(ToolError, match="Approve in the workflow task “Approve”"):
        tools["edit_user"].prepare(context_for(manager), user_id=manager.pk, add_groups=["Approvers"])


# --- redirects -------------------------------------------------------------------------------------


def test_redirects(superuser, news, context_for):
    context = context_for(superuser)
    run(context, "create_redirect", old_path="/Old-News/?x=1", to_page_id=news[0].pk)
    redirect = Redirect.objects.get()
    assert redirect.old_path == "/Old-News?x=1"
    with pytest.raises(ToolError, match="already a redirect"):
        all_tools()["create_redirect"].prepare(context, old_path="/Old-News/?x=1", to_url="https://example.com")
    run(context, "edit_redirect", id=redirect.pk, to_url="https://example.com/news", permanent=False)
    redirect.refresh_from_db()
    assert (redirect.redirect_link, redirect.redirect_page, redirect.is_permanent) == (
        "https://example.com/news",
        None,
        False,
    )
    assert all_tools()["search_redirects"].run(context, query="Old")["total"] == 1


def test_redirects_are_checked_like_the_admin_form(superuser, home, context_for):
    context = context_for(superuser)
    tool = all_tools()["create_redirect"]
    with pytest.raises(ToolError, match="redirect_link: Ensure this value has at most 255 characters"):
        tool.prepare(context, old_path="/long", to_url="https://example.com/" + "a" * 400)
    with pytest.raises(ToolError, match="old_path: Ensure this value has at most 255 characters"):
        tool.prepare(context, old_path="/" + "a" * 400, to_url="https://example.com")
    with pytest.raises(ToolError, match="old_path is empty"):
        tool.prepare(context, old_path=" ", to_url="https://example.com")
    with pytest.raises(ToolError, match="would loop"):
        tool.prepare(context, old_path="/a/", to_url="http://localhost/a")
    run(context, "create_redirect", old_path="/b", to_url="http://localhost/c")
    with pytest.raises(ToolError, match="would loop"):
        tool.prepare(context, old_path="/c", to_url="http://localhost/b/")
    run(context, "create_redirect", old_path="/c", to_url="https://example.com/b")


def test_a_site_redirect_can_be_made_to_work_on_all_sites(superuser, home, context_for):
    context = context_for(superuser)
    run(context, "create_redirect", old_path="/x", site_id=Site.objects.get().pk, to_url="https://example.com")
    redirect = Redirect.objects.get()
    prepared, _result = run(context, "edit_redirect", id=redirect.pk, all_sites=True)
    redirect.refresh_from_db()
    assert redirect.site is None
    assert {"label": "Site", "value": "All sites", "assumed": False} in prepared.rows


def test_a_failed_invitation_is_told_in_the_chat(
    superuser, context_for, monkeypatch, django_capture_on_commit_callbacks
):
    from wagtail_agent.tools import users

    def broken(*args, **kwargs):
        raise ConnectionRefusedError("no mail server")

    monkeypatch.setattr(users, "_send", broken)
    context = context_for(superuser)
    pending = card(context, {"name": "create_users", "arguments": {"users": [{"email": "amal@example.com"}]}})
    with django_capture_on_commit_callbacks(execute=True):
        proposal = proposals.apply(context, pending.pk)
    assert proposal.status == "confirmed"
    assert type(superuser).objects.filter(email="amal@example.com").exists()
    event = context.conversation.messages.filter(role="event").last()
    assert "could not be sent" in event.summary


def test_full_names_fit_the_user_model(superuser, context_for):
    """A single "name" works with first/last-name user models too (and with a `name` field)."""
    run(context_for(superuser), "create_users", users=[{"email": "amal.saleh@example.com", "name": "Amal Saleh"}])
    amal = type(superuser).objects.get(email="amal.saleh@example.com")
    assert (amal.first_name, amal.last_name) == ("Amal", "Saleh")
    run(context_for(superuser), "edit_user", user_id=amal.pk, fields={"name": "Amal S. Saleh"})
    amal.refresh_from_db()
    assert (amal.first_name, amal.last_name) == ("Amal", "S. Saleh")
    found = all_tools()["list_users"].run(context_for(superuser), query="Saleh")
    assert found["users"][0]["name"] == "Amal S. Saleh"
