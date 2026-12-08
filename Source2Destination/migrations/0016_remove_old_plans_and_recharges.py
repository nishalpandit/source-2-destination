from django.db import migrations


def clear_old_plans_and_recharges(apps, schema_editor):
    StudentRecharge = apps.get_model('Source2Destination', 'StudentRecharge')
    RechargePlan = apps.get_model('Source2Destination', 'RechargePlan')
    StudentRecharge.objects.all().delete()
    RechargePlan.objects.all().delete()


class Migration(migrations.Migration):

    dependencies = [
        ('Source2Destination', '0015_alter_rechargeplan_options_rechargeplan_plan_type_and_more'),
    ]

    operations = [
        migrations.RunPython(clear_old_plans_and_recharges, migrations.RunPython.noop),
    ]
