"""The four plans chosen at launch; the superadmin edits them afterwards."""

from django.db import migrations

PLANS = [
    ("Gratuit", 5, True),
    ("Starter", 10, False),
    ("Pro", 50, False),
    ("Ultimate", None, False),
]


def seed(apps, schema_editor):
    Plan = apps.get_model("accounts", "Plan")
    if Plan.objects.exists():
        return
    for position, (name, daily, default) in enumerate(PLANS):
        Plan.objects.create(
            name=name, daily_questions=daily, is_default=default, position=position
        )


class Migration(migrations.Migration):
    dependencies = [("accounts", "0002_user_plan_until_plan_user_plan")]

    operations = [migrations.RunPython(seed, migrations.RunPython.noop)]
