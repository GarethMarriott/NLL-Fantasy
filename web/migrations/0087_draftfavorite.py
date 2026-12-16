from django.conf import settings
from django.db import migrations, models
import django.db.models.deletion


class Migration(migrations.Migration):
    dependencies = [('web', '0086_week_waivers_processed_at'), migrations.swappable_dependency(settings.AUTH_USER_MODEL)]

    operations = [
        migrations.CreateModel(
            name='DraftFavorite',
            fields=[
                ('id', models.AutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('draft', models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.CASCADE, related_name='favorites', to='web.draft')),
                ('rookie_draft', models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.CASCADE, related_name='favorites', to='web.rookiedraft')),
                ('player', models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, to='web.player')),
                ('user', models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, to=settings.AUTH_USER_MODEL)),
            ],
            options={'constraints': [
                models.CheckConstraint(condition=(models.Q(draft__isnull=False, rookie_draft__isnull=True) | models.Q(draft__isnull=True, rookie_draft__isnull=False)), name='favorite_one_draft'),
                models.UniqueConstraint(condition=models.Q(draft__isnull=False), fields=('user', 'player', 'draft'), name='unique_regular_draft_favorite'),
                models.UniqueConstraint(condition=models.Q(rookie_draft__isnull=False), fields=('user', 'player', 'rookie_draft'), name='unique_rookie_draft_favorite'),
            ]},
        ),
    ]