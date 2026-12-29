"""Print the private sites of this host, one name in each line. Runs as root, and asks as the account of each site.

Argument: the text of ``site_access.py``. For a deploy whose cast_hosting does not know private sites; the tool that is
installed may not know them either, so nothing of it is used. After a restore that has not come to its end, the record says
what the site was at last: "private" always counts. "unknown", or a database that does not answer, counts if some release on
this host has private sites.
"""

import json
import subprocess
import sys
from pathlib import Path

RECORDS = Path("/etc/cast-tenants/tenants")
SRV = Path("/srv/cast-tenants")


def is_private(record: dict[str, object], known: bool) -> bool:
    if record.get("restored") == "private":
        return True
    database = SRV / "sites" / str(record["slug"]) / "db.sqlite3"
    # Without a release that has the switch nobody has used it.
    if not known or not database.exists():
        return False
    if record.get("restored") == "unknown":
        return True
    command = ["timeout", "60", "runuser", "-u", f"cast-{record['port']}", "--", "env", "-i", "LANG=C.UTF-8"]
    command += ["/usr/bin/python3", "-I", "-c", sys.argv[1], str(database)]
    answer = subprocess.run(command, stdout=subprocess.PIPE, text=True, cwd="/")
    return answer.returncode != 0 or bool(json.loads(answer.stdout)["private"])


if __name__ == "__main__":
    known = any(SRV.glob("releases/*/hosting/private_site.py"))
    records = [json.loads(path.read_text()) for path in sorted(RECORDS.glob("*.json"))]
    print("\n".join(str(record["slug"]) for record in records if is_private(record, known)))
