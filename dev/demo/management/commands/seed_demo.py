import datetime

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.contrib.auth.models import Permission
from django.core.management.base import BaseCommand
from wagtail.models import GroupPagePermission
from wagtail.models import Page
from wagtail.models import Site

from tests.testapp.models import Category
from tests.testapp.models import HomePage
from tests.testapp.models import NewsIndexPage
from tests.testapp.models import NewsPage

# Local demo logins only (see dev/README.md).
USERS = {"admin": "admin", "editor": "editor"}

NEWS = [
    ("Book fair opens on Thursday", "Culture", True),
    ("معرض الكتاب يفتح أبوابه", "Culture", True),
    ("New library opening hours", "Services", True),
    ("Poetry night with young poets", "Culture", False),
]


class Command(BaseCommand):
    help = "Create a demo site: pages, a snippet category, an admin and an editor."

    def handle(self, *args, **options):
        if HomePage.objects.exists():
            self.stdout.write("The demo site already exists.")
            return
        root = Page.objects.get(depth=1)
        home = root.add_child(instance=HomePage(title="Home", slug="home-demo"))
        Site.objects.update(root_page=home, site_name="Demo")
        index = home.add_child(instance=NewsIndexPage(title="News", slug="news"))
        categories = {name: Category.objects.create(name=name, slug=name.lower()) for name in ("Culture", "Services")}
        for i, (title, category, live) in enumerate(NEWS):
            page = NewsPage(
                title=title,
                slug=f"news-{i + 1}",
                date=datetime.date(2026, 12, 1 + i),
                intro=f"{title}.",
                category=categories[category],
                body=f"<p>{title}. More details soon.</p>",
                live=live,
            )
            index.add_child(instance=page)
            page.save_revision()

        user_model = get_user_model()
        user_model.objects.create_superuser("admin", "admin@example.com", USERS["admin"])
        group = Group.objects.create(name="News editors")
        group.permissions.add(
            Permission.objects.get(codename="access_admin"), Permission.objects.get(codename="use_agent")
        )
        for codename in ("add_page", "change_page", "publish_page"):
            GroupPagePermission.objects.create(
                group=group, page=index, permission=Permission.objects.get(codename=codename)
            )
        editor = user_model.objects.create_user("editor", "editor@example.com", USERS["editor"], first_name="Sara")
        editor.groups.add(group)
        self.stdout.write(self.style.SUCCESS("Demo site created. Log in as admin/admin or editor/editor."))
