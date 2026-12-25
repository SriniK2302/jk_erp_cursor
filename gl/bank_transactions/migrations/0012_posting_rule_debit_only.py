from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("bank_transactions", "0011_bank_line_contra"),
    ]

    operations = [
        migrations.AddField(
            model_name="bankpostingrule",
            name="debit_only",
            field=models.BooleanField(db_default=False, default=False),
        ),
    ]
