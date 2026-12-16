"""A demo site for trying wagtail-agent by hand. Not for production."""

import os
from pathlib import Path

from tests.settings import *  # noqa: F403 - the test site's apps and models

HERE = Path(__file__).resolve().parent.parent
DEBUG = True
ALLOWED_HOSTS = ["*"]
DATABASES = {
    "default": {"ENGINE": "django.db.backends.sqlite3", "NAME": os.environ.get("DEMO_DB") or HERE / "db.sqlite3"}
}
INSTALLED_APPS = ["demo", *INSTALLED_APPS]  # noqa: F405
MIDDLEWARE = [*MIDDLEWARE, "django.middleware.locale.LocaleMiddleware"]  # noqa: F405
MEDIA_ROOT = HERE / "media"
MEDIA_URL = "/media/"
STATIC_ROOT = HERE / "static"
LANGUAGES = [("en", "English"), ("ar", "Arabic")]
WAGTAIL_SITE_NAME = "Demo"

# Set the provider in the admin (Settings -> AI agent), or here. DEMO_SCRIPTED=1
# uses a fake model that searches pages, for trying the chat without an API key.
WAGTAIL_AGENT = {"PROVIDER": "scripted"} if os.environ.get("DEMO_SCRIPTED") else {}
ROOT_URLCONF = "demo.urls"
