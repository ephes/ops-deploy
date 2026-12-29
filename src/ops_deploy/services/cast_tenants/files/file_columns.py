"""Print where the installed release keeps the names of files: a JSON list of [table, column, directory].

``cast-tenants snapshot`` runs it once for all sites, in the directory of the release. The directories are those below
DATA_DIR. So a new model with a file is known by itself. Files in a bucket are not ours.
"""

import json
import os
import sys

sys.path.insert(0, os.getcwd())
# Of no site. Nothing is read or written there.
os.environ.update(
    DJANGO_SETTINGS_MODULE="config.settings",
    DJANGO_READ_DOT_ENV_FILE="false",
    DJANGO_SECRET_KEY="unused",
    SITE_URL="https://template.invalid",
    DATA_DIR="/nonexistent",
)

import django  # noqa: E402

django.setup()

from django.apps import apps  # noqa: E402
from django.conf import settings  # noqa: E402
from django.db.models import FileField  # noqa: E402

found = []
for model in apps.get_models(include_auto_created=True):
    for field in model._meta.local_concrete_fields:
        if isinstance(field, FileField):
            try:
                place = os.path.dirname(field.storage.path("name"))
            except NotImplementedError:
                continue
            found.append([model._meta.db_table, field.column, os.path.relpath(place, settings.DATA_DIR)])
json.dump(found, sys.stdout)
