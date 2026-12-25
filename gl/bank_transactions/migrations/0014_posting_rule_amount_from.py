from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("bank_transactions", "0013_posting_rule_comes_first"),
    ]

    operations = [
        migrations.AddField(
            model_name="bankpostingrule",
            name="amount_from",
            field=models.DecimalField(blank=True, db_default=0, decimal_places=2, default=0, max_digits=14),
        ),
        migrations.RemoveConstraint(model_name="bankpostingrule", name="bank_posting_rules_text_uniq"),
        migrations.AddConstraint(
            model_name="bankpostingrule",
            constraint=models.UniqueConstraint(
                fields=("applies_to", "narration_text", "amount_from"), name="bank_posting_rules_text_uniq"
            ),
        ),
    ]
