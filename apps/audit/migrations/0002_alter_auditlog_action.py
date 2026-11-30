from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('audit', '0001_initial'),
    ]

    operations = [
        migrations.AlterField(
            model_name='auditlog',
            name='action',
            field=models.CharField(
                choices=[
                    ('create', 'Création'),
                    ('update', 'Modification'),
                    ('merge', 'Fusion'),
                    ('delete', 'Suppression'),
                    ('import', 'Import'),
                    ('verify', 'Vérification'),
                    ('reassign', 'Réattribution'),
                ],
                max_length=20,
            ),
        ),
    ]
