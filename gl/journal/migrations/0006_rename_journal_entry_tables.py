from django.db import migrations


class Migration(migrations.Migration):
    # after invoices 0010: that migration still names gl_header and gl_line
    dependencies = [("gl_journal", "0005_tb_table_month"), ("invoices", "0010_new_invoice_tables")]

    # IF EXISTS: in jk_erp_cursor the tables are already renamed; a fresh database still has the old names
    operations = [
        migrations.SeparateDatabaseAndState(
            state_operations=[
                migrations.AlterModelTable(name="glheader", table="journal_entries"),
                migrations.AlterModelTable(name="glline", table="journal_entry_items"),
            ],
            database_operations=[
                migrations.RunSQL(
                    "ALTER TABLE IF EXISTS gl_header RENAME TO journal_entries;"
                    "ALTER TABLE IF EXISTS gl_line RENAME TO journal_entry_items;",
                    "ALTER TABLE IF EXISTS journal_entries RENAME TO gl_header;"
                    "ALTER TABLE IF EXISTS journal_entry_items RENAME TO gl_line;",
                )
            ],
        )
    ]
