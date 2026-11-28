import django.db.models.deletion
import django.utils.timezone
from django.db import migrations, models


class Migration(migrations.Migration):
    """
    Team.hints_taken dostane explicitný through model HintTaken s časom zobratia.
    HintTaken používa existujúcu automatickú M2M tabuľku kos_team_hints_taken,
    takže sa nič nekopíruje - existujúce záznamy budú mať taken_at = NULL."""

    dependencies = [
        ('kos', '0037_year_contact_email'),
    ]

    operations = [
        migrations.SeparateDatabaseAndState(
            state_operations=[
                migrations.CreateModel(
                    name='HintTaken',
                    fields=[
                        ('id', models.AutoField(primary_key=True, serialize=False)),
                        ('team', models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name='hints_taken_set', to='kos.team', verbose_name='Tím')),
                        ('hint', models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name='taken_by', to='kos.hint', verbose_name='Hint')),
                    ],
                    options={
                        'verbose_name': 'zobratý hint',
                        'verbose_name_plural': 'zobraté hinty',
                        'db_table': 'kos_team_hints_taken',
                        'unique_together': {('team', 'hint')},
                    },
                ),
                migrations.AlterField(
                    model_name='team',
                    name='hints_taken',
                    field=models.ManyToManyField(blank=True, through='kos.HintTaken', to='kos.hint', verbose_name='Zobraté hinty'),
                ),
            ],
            database_operations=[],
        ),
        # Najprv bez defaultu, aby existujúce záznamy ostali s NULL
        migrations.AddField(
            model_name='hinttaken',
            name='taken_at',
            field=models.DateTimeField(blank=True, null=True, verbose_name='Čas zobratia'),
        ),
        migrations.AlterField(
            model_name='hinttaken',
            name='taken_at',
            field=models.DateTimeField(blank=True, default=django.utils.timezone.now, null=True, verbose_name='Čas zobratia'),
        ),
        migrations.AlterField(
            model_name='submission',
            name='submitted_at',
            field=models.DateTimeField(auto_now_add=True),
        ),
        # Iba položka „Udalosti“ v menu adminu, bez tabuľky
        migrations.CreateModel(
            name='GameEvent',
            fields=[],
            options={
                'verbose_name': 'udalosť',
                'verbose_name_plural': 'udalosti',
                'proxy': True,
                'indexes': [],
                'constraints': [],
            },
            bases=('kos.puzzleteamstate',),
        ),
    ]
