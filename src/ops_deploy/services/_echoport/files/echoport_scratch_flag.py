# Sets scratch_restore_enabled on one existing Echoport backup target. Run by
# ``manage.py shell -c`` in the Echoport site as the echoport user, after the
# ``PARAMS = ...`` lines that :func:`ops_deploy.services._echoport.target_code`
# prepends (:func:`ops_deploy.services._echoport.enable_scratch_restore`).
#
# Parameters: "name" (the target), "fastdeploy_service" (the runner that must
# serve it). Only a database target without backup_files qualifies. Modes (P["mode"]): check prints "unchanged" when the flag is
# already set, else "pending"; apply sets it and prints "updated" or
# "unchanged". A missing target, one of another runner, one without db_path
# and an Echoport without the field (migration 0013) fail the run. The flag is
# never cleared here.
import sys

from backups.models import BackupTarget

P = PARAMS  # type: ignore[name-defined]  # noqa: F821

if "scratch_restore_enabled" not in {field.name for field in BackupTarget._meta.get_fields()}:
    raise RuntimeError("Echoport lacks scratch_restore_enabled; deploy migration 0013 first")
target = BackupTarget.objects.filter(name=P["name"]).first()
if target is None:
    raise RuntimeError(f"no Echoport target {P['name']!r}; deploy its service first")
if target.fastdeploy_service != P["fastdeploy_service"]:
    raise RuntimeError(f"Echoport target {P['name']!r} is not served by {P['fastdeploy_service']!r}")
if not target.db_path:
    raise RuntimeError(f"Echoport target {P['name']!r} has no db_path; a scratch restore needs one")
if target.backup_files:
    raise RuntimeError(f"Echoport target {P['name']!r} has backup_files; the generic runner's scratch restore takes databases only")
if target.scratch_restore_enabled:
    print("unchanged")
    sys.exit(0)
if P["mode"] == "check":
    print("pending")
    sys.exit(0)
target.scratch_restore_enabled = True
target.save(update_fields=["scratch_restore_enabled"])
print("updated")
