from django.db import migrations, models

MONTH = "Overrides ym (M YYYY MM). On the JK lines a database trigger copies it to ym when it changes."
TRIGGER = """
create function ym_from_ym_or() returns trigger language plpgsql as $$
begin
    -- cleared: back to the month of the entry date
    new.ym := coalesce(nullif(new.ym_or, ''),
        (select 'M ' || to_char(tran_date, 'YYYY MM') from journal_entries where rec_id = new.header_id));
    return new;
end $$;
create trigger journal_entry_items_ym_from_ym_or before update on journal_entry_items
    for each row when (old.ym_or is distinct from new.ym_or) execute function ym_from_ym_or();
"""


class Migration(migrations.Migration):
    dependencies = [("gl_journal", "0009_gl_line_analysis")]

    operations = [
        migrations.RenameField("glline", "rm_or", "ym_or"),
        migrations.RenameField("gllineks", "rm_or", "ym_or"),
        migrations.AlterField("glline", "ym_or", models.CharField(blank=True, db_index=True, default="", help_text=MONTH, max_length=12)),
        migrations.AlterField("gllineks", "ym_or", models.CharField(blank=True, db_index=True, default="", help_text=MONTH, max_length=12)),
        migrations.RunSQL(TRIGGER, "drop trigger journal_entry_items_ym_from_ym_or on journal_entry_items; drop function ym_from_ym_or();"),
    ]
