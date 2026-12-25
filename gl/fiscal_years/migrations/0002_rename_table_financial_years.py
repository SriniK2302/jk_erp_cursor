from django.db import migrations


class Migration(migrations.Migration):
    dependencies = [("fiscal_years", "0001_initial")]

    # IF EXISTS: in jk_erp_cursor the table is already renamed; a fresh database still has the old name
    operations = [
        migrations.SeparateDatabaseAndState(
            state_operations=[migrations.AlterModelTable(name="fiscalyear", table="financial_years")],
            database_operations=[
                migrations.RunSQL(
                    "ALTER TABLE IF EXISTS fiscal_years RENAME TO financial_years",
                    "ALTER TABLE IF EXISTS financial_years RENAME TO fiscal_years",
                )
            ],
        )
    ]
