from django.db.models.signals import post_delete
from django.dispatch import receiver

from .models import AgentUpload


@receiver(post_delete, sender=AgentUpload)
def delete_upload_file(sender, instance, **kwargs):
    """Remove the stored file with its upload (also when its conversation is deleted)."""
    if instance.file:
        instance.file.delete(save=False)
