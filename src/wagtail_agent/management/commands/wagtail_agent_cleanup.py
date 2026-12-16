import json
import re
from datetime import timedelta

from django.core.management.base import BaseCommand
from django.utils import timezone

from wagtail_agent.models import AgentUpload
from wagtail_agent.models import Proposal

UPLOAD_IN_ARGUMENTS = re.compile(r"\bupload:(\d+)\b")


class Command(BaseCommand):
    help = (
        "Delete files dropped into the AI assistant chat once they are old (default: a day), "
        "except those a card waiting for confirmation uses."
    )

    def add_arguments(self, parser):
        parser.add_argument("--hours", type=int, default=24, help="Keep uploads younger than this.")

    def handle(self, *args, hours, **options):
        waiting = Proposal.objects.filter(status=Proposal.Status.PENDING).values_list("actions", flat=True)
        needed = {int(pk) for actions in waiting for pk in UPLOAD_IN_ARGUMENTS.findall(json.dumps(actions))}
        old = AgentUpload.objects.filter(created_at__lt=timezone.now() - timedelta(hours=hours)).exclude(pk__in=needed)
        count = 0
        for upload in old.iterator():
            upload.delete()  # the file goes with it (signals.delete_upload_file)
            count += 1
        self.stdout.write(f"Deleted {count} old uploads.")
