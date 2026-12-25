from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("bank_transactions", "0012_posting_rule_debit_only"),
    ]

    operations = [
        migrations.AddField(
            model_name="bankpostingrule",
            name="comes_first",
            field=models.BooleanField(db_default=False, default=False),
        ),
    ]
