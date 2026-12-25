from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("gl_journal", "0008_ks_journal")]

    operations = [
        migrations.AddField("glline", "main_analysis", models.CharField(blank=True, max_length=200, null=True)),
        migrations.AddField("glline", "sub_analysis", models.CharField(blank=True, max_length=50, null=True)),
    ]
