import tempfile
from pathlib import Path

from django.contrib.staticfiles.storage import staticfiles_storage
from django.core.management import call_command
from django.test import SimpleTestCase, override_settings


class VersionedStaticFilesTests(SimpleTestCase):
    def test_collected_files_have_a_content_hash_in_their_url(self):
        with tempfile.TemporaryDirectory() as root, override_settings(STATIC_ROOT=root):
            self.assertEqual(
                staticfiles_storage.url("css/dashboard.css"), "/static/css/dashboard.css"
            )
            call_command("collectstatic", interactive=False, verbosity=0)
            with override_settings(STATIC_ROOT=root):
                url = staticfiles_storage.url("css/dashboard.css")
            self.assertRegex(url, r"^/static/css/dashboard\.[0-9a-f]{12}\.css$")
            self.assertTrue((Path(root) / url.removeprefix("/static/")).is_file())
            # Other sites and e-mail signatures link to the plain names.
            self.assertTrue((Path(root) / "css/szlg-consent.css").is_file())
