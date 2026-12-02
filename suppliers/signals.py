"""suppliers/signals.py — новий лист у пошті → чи це відповідь постачальника на запит (RFQ), suppliers/services/rfq.py;
🚦 етап постачальника змінився (будь-де) → `stage_at` і подія історії; запит надіслали / відповіли → етап
(suppliers/services/stages.py)."""
import logging

from django.db import transaction
from django.db.models.signals import post_delete, post_save, pre_save
from django.dispatch import receiver

logger = logging.getLogger(__name__)


@receiver(post_save, sender="email_assistant.EmailMessage", dispatch_uid="suppliers_rfq_reply")
def rfq_reply(sender, instance, created, **kwargs):
    if not created or kwargs.get("raw"):
        return

    def run():
        try:
            from suppliers.models import SupplierRequestRecipient
            if not SupplierRequestRecipient.objects.exclude(state=SupplierRequestRecipient.PLANNED).exists():
                return
            from suppliers.services.rfq import on_incoming
            on_incoming(instance)
        except Exception:  # noqa: BLE001 — збій тут не має зупиняти синхронізацію пошти
            logger.warning("suppliers: rfq reply check failed for message %s", instance.pk, exc_info=True)

    transaction.on_commit(run)


@receiver([post_save, post_delete], sender="inventory.Supplier", dispatch_uid="suppliers_mail_link_reset")
@receiver([post_save, post_delete], sender="suppliers.SupplierContact", dispatch_uid="suppliers_mail_link_reset_c")
def mail_link_reset(sender, **kwargs):
    """Змінили постачальника / контакт — довідник адрес для 🏭 у пошті зібрати заново (suppliers/services/mail_link.py)."""
    from suppliers.services.mail_link import reset
    reset()


@receiver(pre_save, sender="inventory.Supplier", dispatch_uid="suppliers_stage_old")
def stage_old(sender, instance, raw=False, **kwargs):
    if raw:
        return
    instance._stage_old = (sender.objects.filter(pk=instance.pk).values_list("status", flat=True).first()
                           if instance.pk else None)


@receiver(post_save, sender="inventory.Supplier", dispatch_uid="suppliers_stage_history")
def stage_history(sender, instance, created, raw=False, **kwargs):
    """🚦 Етап змінився: з якого дня (`stage_at`) і подія історії «🌱 Нові → ✉️ Написати: причина» — хто й звідки."""
    if raw:
        return
    old = getattr(instance, "_stage_old", None)
    if not created and (old is None or old == instance.status):
        return
    from django.utils import timezone
    from suppliers.models import SupplierEvent
    from suppliers.services import stages
    now = timezone.now()
    sender.objects.filter(pk=instance.pk).update(stage_at=now)
    instance.stage_at = now
    if created:
        return
    user = getattr(instance, "_stage_user", None)
    reason = instance.stage_reason if instance.status in (sender.STATUS_PAUSED, sender.STATUS_REJECTED,
                                                          sender.STATUS_BLOCKED) else ""
    SupplierEvent.objects.create(supplier=instance, kind=SupplierEvent.STAGE,
                                 user=user if getattr(user, "pk", None) else None,
                                 text=stages.event_text(old, instance.status, reason,
                                                        getattr(instance, "_stage_note", "")))
    instance._stage_old = instance.status
    instance._stage_user = instance._stage_note = None


@receiver(post_save, sender="suppliers.SupplierRequestRecipient", dispatch_uid="suppliers_stage_rfq")
def stage_from_rfq(sender, instance, raw=False, **kwargs):
    """Запит надіслали → «⏳ Чекаємо відповідь», відповіли → «💬 Відповіли» (лише з етапів до них)."""
    if raw:
        return
    try:
        from suppliers.services import stages
        stages.on_rfq(instance)
    except Exception:  # noqa: BLE001 — етап — підказка, запит не має від цього падати
        logger.warning("suppliers: stage from RFQ failed for recipient %s", instance.pk, exc_info=True)
