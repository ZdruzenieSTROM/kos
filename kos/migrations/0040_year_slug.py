from django.db import migrations, models
from django.utils.text import slugify
from unidecode import unidecode


def populate_slugs(apps, schema_editor):
    Year = apps.get_model('kos', 'Year')
    used = set()
    for year in Year.objects.order_by('pk'):
        base = slugify(unidecode(year.name)) or 'rocnik'
        slug, i = base, 2
        while slug in used:
            slug, i = f'{base}-{i}', i + 1
        used.add(slug)
        year.slug = slug
        year.save(update_fields=['slug'])


class Migration(migrations.Migration):

    dependencies = [
        ('kos', '0039_team_amount_paid'),
    ]

    operations = [
        migrations.AddField(
            model_name='year',
            name='slug',
            field=models.SlugField(max_length=100, null=True),
        ),
        migrations.RunPython(populate_slugs, migrations.RunPython.noop),
        migrations.AlterField(
            model_name='year',
            name='slug',
            field=models.SlugField(
                help_text='Použije sa v URL archívu, napr. kos-2026',
                max_length=100, unique=True, verbose_name='Slug'),
        ),
    ]
