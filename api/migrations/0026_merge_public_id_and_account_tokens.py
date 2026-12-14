from django.db import migrations


class Migration(migrations.Migration):
    dependencies = [
        ("api", "0024_customuser_public_id"),
        ("api", "0025_account_tokens_and_configurable_token_lifetimes"),
    ]

    operations = []
