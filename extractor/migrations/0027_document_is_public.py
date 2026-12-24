# Generated for the explicit public-corpus tenancy model.

from django.db import migrations, models


def backfill_unowned_documents_public(apps, schema_editor):
    """Preserve legacy shared visibility: unowned rows were readable by all.

    Under the is_public model, ownerless alone no longer implies shared
    access, so previously-unowned rows must be explicitly marked public to
    keep their existing audience. Owned rows stay private (default False).
    """
    SourceDocument = apps.get_model("extractor", "SourceDocument")  # NOSONAR python:S117 -- frozen migration artifact
    SourceDocument.objects.filter(uploaded_by__isnull=True).update(is_public=True)


class Migration(migrations.Migration):
    dependencies = [
        ("extractor", "0026_document_path_and_expiry_indexes"),
    ]

    operations = [
        migrations.AddField(
            model_name="sourcedocument",
            name="is_public",
            field=models.BooleanField(default=False),
        ),
        migrations.RunPython(backfill_unowned_documents_public, migrations.RunPython.noop),
    ]
