"""An interpretation is about one or several articles of the same version.

Each existing interpretation keeps its article (as its only one) and gets that
article's version. Reversible: going back keeps the first article (rulebook order)."""

import django.db.models.deletion
from django.db import migrations, models


def forwards(apps, schema_editor):
    Interpretation = apps.get_model("rules", "Interpretation")
    Link = Interpretation.articles.through
    notes = list(Interpretation.objects.select_related("article"))
    for note in notes:
        note.version_id = note.article.version_id
    Interpretation.objects.bulk_update(notes, ["version"], batch_size=500)
    Link.objects.bulk_create(
        [Link(interpretation_id=n.pk, rulearticle_id=n.article_id) for n in notes],
        batch_size=500,
    )


def backwards(apps, schema_editor):
    Interpretation = apps.get_model("rules", "Interpretation")
    notes = list(Interpretation.objects.prefetch_related("articles"))
    for note in notes:
        articles = sorted(note.articles.all(), key=lambda a: (a.position, a.pk))
        if not articles:
            raise RuntimeError(f"Interpretation {note.pk} has no article.")
        note.article_id = articles[0].pk
    Interpretation.objects.bulk_update(notes, ["article"], batch_size=500)


class Migration(migrations.Migration):
    dependencies = [
        ("rules", "0003_embedding_job"),
    ]

    operations = [
        # Free the reverse name, and let the old link be empty while it goes.
        migrations.AlterField(
            model_name="interpretation",
            name="article",
            field=models.ForeignKey(
                null=True,
                on_delete=django.db.models.deletion.CASCADE,
                related_name="+",
                to="rules.rulearticle",
            ),
        ),
        migrations.AddField(
            model_name="interpretation",
            name="articles",
            field=models.ManyToManyField(
                related_name="interpretations", to="rules.rulearticle"
            ),
        ),
        migrations.AddField(
            model_name="interpretation",
            name="version",
            field=models.ForeignKey(
                null=True,
                on_delete=django.db.models.deletion.CASCADE,
                related_name="interpretations",
                to="rules.ruleversion",
            ),
        ),
        migrations.RunPython(forwards, backwards),
        migrations.AlterModelOptions(
            name="interpretation",
            options={"ordering": ["version", "-date", "pk"]},
        ),
        migrations.RemoveField(model_name="interpretation", name="article"),
        migrations.AlterField(
            model_name="interpretation",
            name="version",
            field=models.ForeignKey(
                on_delete=django.db.models.deletion.CASCADE,
                related_name="interpretations",
                to="rules.ruleversion",
            ),
        ),
    ]
