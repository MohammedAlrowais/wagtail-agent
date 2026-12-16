import datetime

import pytest
from django.contrib.auth.models import Group
from django.contrib.auth.models import Permission
from wagtail.models import GroupPagePermission
from wagtail.models import Page
from wagtail.models import Site

from tests.testapp.models import HomePage
from tests.testapp.models import NewsIndexPage
from tests.testapp.models import NewsPage
from wagtail_agent.models import Conversation
from wagtail_agent.providers import scripted
from wagtail_agent.tools import AgentContext


@pytest.fixture(autouse=True)
def script():
    """The scripted model's queue of turns, emptied around each test."""
    scripted.SCRIPT.clear()
    scripted.CALLS.clear()
    yield scripted.SCRIPT
    scripted.SCRIPT.clear()
    scripted.CALLS.clear()


@pytest.fixture
def home(db):
    root = Page.objects.get(depth=1)
    home = HomePage(title="Home", slug="home-page")
    root.add_child(instance=home)
    Site.objects.update(root_page=home, site_name="Test site")
    return home


@pytest.fixture
def news_index(home):
    index = NewsIndexPage(title="News", slug="news")
    home.add_child(instance=index)
    return index


@pytest.fixture
def news(news_index):
    pages = []
    for title, live in [("Book fair opens", True), ("Library hours", True), ("Poetry night", False)]:
        page = NewsPage(title=title, date=datetime.date(2026, 12, 1), intro=f"About {title}", live=live)
        news_index.add_child(instance=page)
        page.save_revision()
        pages.append(page)
    return pages


@pytest.fixture
def superuser(django_user_model):
    return django_user_model.objects.create_superuser("admin", "admin@example.com", "pw")


@pytest.fixture
def editor(django_user_model, news_index):
    """Can use the agent and edit pages under News; nothing else."""
    group = Group.objects.create(name="News editors")
    group.permissions.add(
        Permission.objects.get(codename="access_admin"),
        Permission.objects.get(codename="use_agent"),
    )
    for codename in ("add_page", "change_page"):
        GroupPagePermission.objects.create(
            group=group, page=news_index, permission=Permission.objects.get(codename=codename)
        )
    user = django_user_model.objects.create_user("editor", "editor@example.com", "pw", first_name="Sara")
    user.groups.add(group)
    return user


@pytest.fixture
def outsider(django_user_model):
    """Can open the admin but may not use the agent."""
    user = django_user_model.objects.create_user("outsider", "outsider@example.com", "pw")
    user.user_permissions.add(Permission.objects.get(codename="access_admin"))
    return user


@pytest.fixture
def context_for(home):
    def _context(user):
        conversation = Conversation.objects.create(user=user)
        return AgentContext(user=user, conversation=conversation, site=Site.objects.get())

    return _context
