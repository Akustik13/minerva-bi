from django.db import migrations


class Migration(migrations.Migration):
    """«Налаштування пошти» у меню (без verbose_name_plural Django дописував «s»: «Налаштування Email асистентаs»)."""

    dependencies = [
        ('email_assistant', '0040_mailbox_microsoft_oauth'),
    ]

    operations = [
        migrations.AlterModelOptions(
            name='emailsettings',
            options={'verbose_name': 'Налаштування Email асистента', 'verbose_name_plural': 'Налаштування пошти'},
        ),
    ]
