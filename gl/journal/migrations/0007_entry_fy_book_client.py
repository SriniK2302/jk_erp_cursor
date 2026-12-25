from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("gl_journal", "0006_rename_journal_entry_tables")]

    # IF NOT EXISTS: jk_erp_cursor already has these columns
    operations = [
        migrations.SeparateDatabaseAndState(
            state_operations=[
                migrations.AddField("glheader", "fy", models.CharField(blank=True, max_length=4, null=True)),
                migrations.AddField("glheader", "book", models.CharField(blank=True, max_length=20, null=True)),
                migrations.AddField("glline", "client_id", models.BigIntegerField(blank=True, null=True)),
            ],
            database_operations=[
                migrations.RunSQL(
                    "ALTER TABLE journal_entries ADD COLUMN IF NOT EXISTS fy varchar(4), ADD COLUMN IF NOT EXISTS book varchar(20);"
                    "ALTER TABLE journal_entry_items ADD COLUMN IF NOT EXISTS client_id bigint;",
                    migrations.RunSQL.noop,
                )
            ],
        )
    ]
