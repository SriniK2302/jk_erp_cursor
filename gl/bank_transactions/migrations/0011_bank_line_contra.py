import django.db.models.deletion
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("bank_transactions", "0010_bank_posting_rules")]

    operations = [
        migrations.AddField(
            model_name="banktransactionsource",
            name="contra",
            field=models.OneToOneField(
                blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL,
                related_name="+", to="bank_transactions.banktransactionsource",
            ),
        ),
    ]
