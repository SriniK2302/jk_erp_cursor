from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("bank_transactions", "0008_banktransactionsourceob_ob_credit_and_more")]

    # IF NOT EXISTS: jk_erp_cursor already has these columns
    operations = [
        migrations.SeparateDatabaseAndState(
            state_operations=[
                migrations.AddField("sourcebankcashac", "posting_book", models.CharField(blank=True, max_length=10, null=True)),
                migrations.AddField("banktransactionsource", "use_alternate_posting_book", models.CharField(blank=True, max_length=1, null=True)),
                migrations.AddField("banktransactionsource", "posted_to_jv", models.CharField(blank=True, max_length=1, null=True)),
            ],
            database_operations=[
                migrations.RunSQL(
                    "ALTER TABLE source_bank_cash_acs ADD COLUMN IF NOT EXISTS posting_book varchar(10);"
                    "ALTER TABLE bank_transactions_source ADD COLUMN IF NOT EXISTS use_alternate_posting_book varchar(1),"
                    " ADD COLUMN IF NOT EXISTS posted_to_jv varchar(1);",
                    migrations.RunSQL.noop,
                )
            ],
        )
    ]
