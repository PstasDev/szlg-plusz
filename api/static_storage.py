from django.contrib.staticfiles.storage import ManifestStaticFilesStorage


class VersionedStaticFilesStorage(ManifestStaticFilesStorage):
    """Puts a content hash in file names, so caches never serve an outdated file.

    Files without a manifest entry keep their plain name. This way tests and a
    server on which collectstatic has not run yet still work.
    """

    def stored_name(self, name):
        if self.hash_key(self.clean_name(name)) not in self.hashed_files:
            return name
        return super().stored_name(name)
