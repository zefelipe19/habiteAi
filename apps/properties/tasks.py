import logging
from datetime import timedelta
from io import BytesIO

from celery import shared_task
from django.core.files.base import ContentFile
from django.db.models import Q
from django.utils import timezone
from PIL import Image, ImageOps

from .models import PropertyImage


logger = logging.getLogger(__name__)


@shared_task(ignore_result=True, acks_late=True)
def generate_property_thumbnails():
    now = timezone.now()
    due = PropertyImage.objects.filter(thumbnail='').exclude(image='').filter(
        Q(thumbnail_retry_at__isnull=True) | Q(thumbnail_retry_at__lte=now),
    )
    for photo in list(due.order_by('pk')[:20]):
        current = PropertyImage.objects.filter(pk=photo.pk, image=photo.image.name, thumbnail='')
        if not due.filter(pk=photo.pk, image=photo.image.name).update(thumbnail_retry_at=now + timedelta(minutes=30)):
            continue
        try:
            with photo.image.open('rb') as source, Image.open(source) as original, BytesIO() as output:
                with ImageOps.exif_transpose(original) as preview:
                    preview.thumbnail((960, 960), Image.Resampling.LANCZOS)
                    preview.save(output, format='WEBP', quality=80)
                photo.thumbnail.save(f'{photo.pk}.webp', ContentFile(output.getvalue()), save=False)
        except (OSError, Image.DecompressionBombError):
            logger.warning('Could not create the thumbnail for property image %s.', photo.pk)
            continue

        try:
            saved = current.update(thumbnail=photo.thumbnail.name, thumbnail_retry_at=None)
        except Exception:
            photo.thumbnail.delete(save=False)
            raise
        if not saved:
            photo.thumbnail.delete(save=False)
