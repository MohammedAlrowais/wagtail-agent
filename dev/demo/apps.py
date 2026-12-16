import os

from django.apps import AppConfig


class DemoConfig(AppConfig):
    name = "demo"

    def ready(self):
        if os.environ.get("DEMO_SCRIPTED"):
            from . import fake_model

            fake_model.install()
