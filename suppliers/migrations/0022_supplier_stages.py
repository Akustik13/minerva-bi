"""🚦 Етапи постачальників: подія історії «🚦 Етап» і перенесення — «🌱 Нові» (колишні «Потенційний»), яким уже
надсилали запит, → «⏳ Чекаємо відповідь», ті, хто відповів, → «💬 Відповіли» (з подією в історії)."""
from django.db import migrations, models
from django.utils import timezone

REPLIED_STATES = ("replied", "quoted", "declined")
SENT_STATES = ("sent", "silent")
LABELS = {"potential": "🌱 Нові", "waiting": "⏳ Чекаємо відповідь", "replied": "💬 Відповіли"}


def forwards(apps, schema_editor):
    Supplier = apps.get_model("inventory", "Supplier")
    Recipient = apps.get_model("suppliers", "SupplierRequestRecipient")
    Event = apps.get_model("suppliers", "SupplierEvent")
    now = timezone.now()
    for s in Supplier.objects.filter(status="potential"):
        rows = list(Recipient.objects.filter(supplier_id=s.pk).values_list("state", "request__code"))
        replied = [code for state, code in rows if state in REPLIED_STATES]
        sent = [code for state, code in rows if state in SENT_STATES]
        if replied:
            new, codes = "replied", replied
        elif sent:
            new, codes = "waiting", sent
        else:
            continue
        Supplier.objects.filter(pk=s.pk).update(status=new, stage_at=now)
        Event.objects.create(supplier_id=s.pk, kind="stage", created_at=now,
                             text=f"{LABELS['potential']} → {LABELS[new]} · Minerva: за запитом "
                                  + ", ".join(sorted({c for c in codes if c})))


def backwards(apps, schema_editor):
    Supplier = apps.get_model("inventory", "Supplier")
    Supplier.objects.filter(status__in=("review", "contact", "waiting", "replied", "testing")).update(
        status="potential")
    Supplier.objects.filter(status="rejected").update(status="paused")


class Migration(migrations.Migration):

    dependencies = [
        ('suppliers', '0021_rfq_custom_columns'),
        ('inventory', '0053_supplier_stages'),
    ]

    operations = [
        migrations.AlterField(
            model_name='supplierevent',
            name='kind',
            field=models.CharField(choices=[('created', '🆕 Створено'), ('mail', '✉️ Лист'), ('card', '📷 Візитка / флаєр'), ('contact', '👤 Контакт'), ('ai', '🧠 AI'), ('request', '📨 Запит'), ('note', '📝 Примітка'), ('merge', '🔀 Злиття'), ('stage', '🚦 Етап')], default='note', max_length=10),
        ),
        migrations.RunPython(forwards, backwards),
    ]
