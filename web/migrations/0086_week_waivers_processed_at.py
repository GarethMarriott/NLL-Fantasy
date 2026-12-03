from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [('web', '0085_alter_league_default_goalie_scoring')]

    operations = [
        migrations.AddField(
            model_name='week',
            name='waivers_processed_at',
            field=models.DateTimeField(blank=True, null=True),
        ),
    ]