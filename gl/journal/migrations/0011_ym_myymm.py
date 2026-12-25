from django.db import migrations, models

YM = "Line reporting month (MYYMM; lines before FY26 have M YYYY MM)."
YM_OR = "Overrides ym (MYYMM). On the JK lines a database trigger copies it to ym when it changes."
FUNCTION = """
create or replace function ym_from_ym_or() returns trigger language plpgsql as $$
begin
    -- cleared: back to the month of the entry date
    new.ym := coalesce(nullif(new.ym_or, ''),
        (select to_char(tran_date, '"M"YYMM') from journal_entries where rec_id = new.header_id));
    return new;
end $$;
"""


def month(help_text):
    return models.CharField(blank=True, db_index=True, default="", help_text=help_text, max_length=12)


class Migration(migrations.Migration):
    dependencies = [("gl_journal", "0010_ym_or")]

    operations = [
        migrations.AlterField("glline", "ym", month(YM)),
        migrations.AlterField("gllineks", "ym", month(YM)),
        migrations.AlterField("glline", "ym_or", month(YM_OR)),
        migrations.AlterField("gllineks", "ym_or", month(YM_OR)),
        migrations.RunSQL(FUNCTION, migrations.RunSQL.noop),
    ]
