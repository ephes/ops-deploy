"""Reconcile a monitoring Viewer and stage a separate Influx read authorization."""

import json
import shlex
from typing import Annotated

from pydantic import Field
from pyinfra.api import deploy

from ops_deploy.base import RoleConfig
from ops_deploy.core.secrets import SecretContent, SecretValues
from ops_deploy.helpers.probes import probe, verify_probe
from ops_deploy.ops import secret_stdin
from ops_deploy.services.graphyard.core import HEALTH_EXPORT_BUCKET, INFLUX_FLUX_TOKEN

Login = Annotated[str, Field(pattern=r"^[a-z][a-z0-9_-]{0,62}$")]


class GraphyardAccessConfig(RoleConfig):
    login: Login


# Keep the password comparison read-only. Never log in as the Viewer. All writes
# go through Grafana's local admin API, with redirects and proxies disabled.
VIEWER = """\
import base64, hashlib, json, sqlite3, sys, urllib.request
login, mode = sys.argv[1:]
admin, password = json.loads(sys.stdin.readline())
db = sqlite3.connect("file:/var/lib/graphyard/grafana/grafana.db?mode=ro", uri=True)


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def api(method, path, body):
    headers = {"Content-Type": "application/json", "X-Grafana-Org-Id": "1",
               "Authorization": "Basic " + base64.b64encode(("admin:" + admin).encode()).decode()}
    request = urllib.request.Request("http://127.0.0.1:3300/api/" + path,
                                     json.dumps(body).encode(), headers, method=method)
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect)
    with opener.open(request, timeout=10) as response:
        response.read()


def user():
    return db.execute("SELECT id,is_admin,is_disabled,salt,password FROM user WHERE login=?", (login,)).fetchone()


row = user()
if not row and mode == "ensure":
    api("POST", "admin/users", {"name": login, "login": login, "email": login + "@localhost.invalid",
                                "password": password, "OrgId": 1})
    row = user()
if not row:
    print("missing")
    sys.exit(0)
uid, is_admin, disabled, salt, stored = row
roles = dict(db.execute("SELECT org_id,role FROM org_user WHERE user_id=?", (uid,)))
if is_admin or disabled or set(roles) - {1} or login == "admin":
    sys.exit("refusing to repurpose a privileged, disabled or multi-org user")
matches = hashlib.pbkdf2_hmac("sha256", password.encode(), salt.encode(), 10000, dklen=50).hex() == stored
if mode == "ensure":
    if roles.get(1) != "Viewer":
        if 1 in roles:
            api("PATCH", f"orgs/1/users/{uid}", {"role": "Viewer"})
        else:
            api("POST", "orgs/1/users", {"loginOrEmail": login, "role": "Viewer"})
    if not matches:
        api("PUT", f"admin/users/{uid}/password", {"password": password})
else:
    print("ok" if matches and roles == {1: "Viewer"} else "pending")
"""


def reader_command(mode: str) -> str:
    return shlex.join(
        [
            "python3",
            "-I",
            "-c",
            INFLUX_FLUX_TOKEN,
            "http://127.0.0.1:8086",
            "graphyard",
            HEALTH_EXPORT_BUCKET,
            "graphyard-health-read",
            "/etc/graphyard/health-read.env",
            "-",
            "reader-" + mode,
        ]
    )


@deploy("Reconcile Graphyard access")
def deploy_graphyard_access(cfg: GraphyardAccessConfig, secrets: SecretValues) -> None:
    secrets.require(("grafana_admin_password", "grafana_viewer_password", "influx_token"))
    if cfg.login == "admin" or secrets["grafana_admin_password"] == secrets["grafana_viewer_password"]:
        raise ValueError("the Viewer needs a separate login and password")
    viewer = json.dumps([secrets["grafana_admin_password"], secrets["grafana_viewer_password"]]) + "\n"
    command = shlex.join(["python3", "-I", "-c", VIEWER, cfg.login])
    for name, check, ensure, payload in (
        ("Grafana Viewer", command + " check", command + " ensure", viewer),
        (
            "health read authorization",
            reader_command("check"),
            reader_command("ensure"),
            secrets["influx_token"] + "\n",
        ),
    ):
        if probe(check, name=name, stdin=payload) != "ok":
            secret_stdin(name="Ensure " + name, command=ensure, content=SecretContent(payload))
            verify_probe(check, name=name, expect="ok", stdin=payload)
