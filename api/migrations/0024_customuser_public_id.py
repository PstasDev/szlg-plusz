import uuid

from django.db import migrations, models


def populate_public_ids(apps, schema_editor):
    CustomUser = apps.get_model("api", "CustomUser")
    batch = []
    users = CustomUser.objects.filter(public_id__isnull=True).only("pk").iterator()
    for user in users:
        user.public_id = uuid.uuid4()
        batch.append(user)
        if len(batch) == 1000:
            CustomUser.objects.bulk_update(batch, ["public_id"])
            batch.clear()
    if batch:
        CustomUser.objects.bulk_update(batch, ["public_id"])


class Migration(migrations.Migration):
    dependencies = [
        ("api", "0023_customuser_profile_picture_allowed_and_more"),
    ]

    operations = [
        migrations.AddField(
            model_name="customuser",
            name="public_id",
            field=models.UUIDField(editable=False, null=True),
        ),
        migrations.RunPython(populate_public_ids, migrations.RunPython.noop),
        migrations.AlterField(
            model_name="customuser",
            name="public_id",
            field=models.UUIDField(default=uuid.uuid4, editable=False, unique=True),
        ),
    ]
