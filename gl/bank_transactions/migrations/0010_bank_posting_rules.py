import django.db.models.deletion
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("bank_transactions", "0009_posting_book_columns"),
        ("config", "0013_chartofaccount"),
    ]

    operations = [
        migrations.CreateModel(
            name="BankPostingRule",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("applies_to", models.CharField(choices=[("CARD", "Firm's credit cards"), ("BANK", "Firm's bank accounts"), ("OWN", "Srinivasan K's own accounts")], max_length=4)),
                ("narration_text", models.CharField(max_length=100)),
                ("cross_posting", models.BooleanField(default=False)),
                ("remark", models.CharField(blank=True, default="", max_length=200)),
                ("updated_on", models.DateTimeField(auto_now=True)),
                ("account", models.ForeignKey(blank=True, db_column="account_code", null=True, on_delete=django.db.models.deletion.PROTECT, related_name="bank_posting_rules", to="config.chartofaccount", to_field="account_code")),
            ],
            options={"db_table": "bank_posting_rules", "ordering": ["applies_to", "narration_text"]},
        ),
        migrations.AddConstraint(
            model_name="bankpostingrule",
            constraint=models.UniqueConstraint(fields=("applies_to", "narration_text"), name="bank_posting_rules_text_uniq"),
        ),
    ]
