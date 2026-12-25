import django.db.models.deletion
from django.conf import settings
from django.db import migrations, models

SOURCES = ["Sales", "Purchases", "Payroll", "FA", "JV", "Cash", "Bank", "Other"]


def month(help_text):
    return models.CharField(blank=True, db_index=True, default="", help_text=help_text, max_length=12)


class Migration(migrations.Migration):
    """journal_entries_ks and journal_entry_items_ks: the same journal for Srinivasan K's own book."""

    dependencies = [
        ("gl_journal", "0007_entry_fy_book_client"),
        ("config", "0013_chartofaccount"),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.CreateModel(
            name="GlHeaderKs",
            fields=[
                ("rec_id", models.BigAutoField(primary_key=True, serialize=False)),
                ("tran_date", models.DateField(db_index=True)),
                ("tran_id", models.CharField(db_index=True, help_text="Business transaction id (document / batch id within source).", max_length=40)),
                ("source", models.CharField(choices=[(s, s) for s in SOURCES], db_index=True, max_length=20)),
                ("narration", models.TextField(blank=True, default="")),
                ("ym", month("Reporting month key, e.g. M YYYY MM as stored by your convention.")),
                ("line_count", models.PositiveIntegerField(default=0)),
                ("status", models.CharField(choices=[("fresh", "Fresh"), ("authorised", "Authorised")], db_index=True, default="fresh", max_length=12)),
                ("fy", models.CharField(blank=True, max_length=4, null=True)),
                ("book", models.CharField(blank=True, max_length=20, null=True)),
                ("created_on", models.DateTimeField(auto_now_add=True)),
                ("updated_on", models.DateTimeField(auto_now=True)),
                ("created_by", models.ForeignKey(on_delete=django.db.models.deletion.PROTECT, related_name="created_%(class)s_set", to=settings.AUTH_USER_MODEL)),
            ],
            options={"db_table": "journal_entries_ks", "ordering": ["-tran_date", "-rec_id"], "abstract": False},
        ),
        migrations.CreateModel(
            name="GlLineKs",
            fields=[
                ("rec_id", models.BigAutoField(primary_key=True, serialize=False)),
                ("line_no", models.PositiveSmallIntegerField()),
                ("line_description", models.CharField(blank=True, default="", max_length=500)),
                ("amount", models.DecimalField(decimal_places=2, default=0, help_text="Signed: debit positive (+), credit negative (−).", max_digits=18)),
                ("ym", month("Line reporting month (M YYYY MM as stored).")),
                ("rm_or", month("RM / OR month key (M YYYY MM as stored).")),
                ("value_ym", month("Value month (M YYYY MM as stored).")),
                ("client_id", models.BigIntegerField(blank=True, null=True)),
                ("created_on", models.DateTimeField(auto_now_add=True)),
                ("updated_on", models.DateTimeField(auto_now=True)),
                ("account", models.ForeignKey(db_column="account_code", on_delete=django.db.models.deletion.PROTECT, related_name="gl_lines_ks", to="config.chartofaccount", to_field="account_code")),
                ("header", models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name="lines", to="gl_journal.glheaderks")),
            ],
            options={"db_table": "journal_entry_items_ks", "ordering": ["header", "line_no"], "abstract": False},
        ),
        migrations.AddConstraint(
            model_name="gllineks",
            constraint=models.UniqueConstraint(fields=("header", "line_no"), name="gl_line_ks_header_line_no_uniq"),
        ),
    ]
