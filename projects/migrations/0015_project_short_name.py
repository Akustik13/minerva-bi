# Скорочена назва проєкту — як його називають між собою (список, мітки листів, портфель, пошук).

from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("projects", "0014_plan_review_meetings"),
    ]

    operations = [
        migrations.AddField(
            model_name="project",
            name="short_name",
            field=models.CharField(blank=True, default="", max_length=40, verbose_name="Скорочено",
                                   help_text="Як ви називаєте проєкт між собою (напр. «Швейцарці»): у списку "
                                             "проєктів, мітках листів, портфелі; пошук знаходить і за ним"),
        ),
    ]
