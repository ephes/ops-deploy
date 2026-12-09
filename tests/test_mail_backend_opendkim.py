"""OpenDKIM signs both one-click unsubscribe header fields (RFC 8058 section 4).

The template test always runs. The signing test needs real OpenDKIM and is
skipped unless ``MAIL_BACKEND_OPENDKIM_DOCKER_CONTAINER`` names the full ID of
the owned fixture container (``docs/services/mail_backend.md``, "DKIM signed
header fields"). It signs synthetic messages through the milter with the
rendered ``opendkim.conf`` and, as the baseline, the same file without its
``SignHeaders`` line (libopendkim's default list), using a throwaway key made
in the container, and verifies every signature with dkimpy against that key.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import uuid

import pytest

from ops_deploy.core.secrets import SecretRef, SecretValues
from ops_deploy.services.mail_backend import MailBackendConfig
from ops_deploy.services.mail_backend.render import render_role

# libopendkim 2.11 (Ubuntu 24.04 2.11.0~beta2) signs these when no SignHeaders
# is set: RFC 6376 section 5.4.1's list plus Resent-Sender. Read from the
# library's string table.
LIBOPENDKIM_DEFAULT_SIGN_HEADERS = [
    "From",
    "Reply-To",
    "Subject",
    "Date",
    "To",
    "Cc",
    "Resent-Date",
    "Resent-From",
    "Resent-Sender",
    "Resent-To",
    "Resent-Cc",
    "In-Reply-To",
    "References",
    "List-Id",
    "List-Help",
    "List-Unsubscribe",
    "List-Subscribe",
    "List-Post",
    "List-Owner",
    "List-Archive",
]

CFG = MailBackendConfig(domains=("news.example.test",), initial_user="owner", initial_user_domain="news.example.test")
SECRETS = SecretValues(SecretRef("fixture.yml"), {"postgres_password": "fixture", "relay_password": "fixture"})


def directives(conf: str) -> dict[str, list[str]]:
    found: dict[str, list[str]] = {}
    for line in conf.splitlines():
        if line.strip() and not line.lstrip().startswith("#"):
            name, _, value = line.strip().partition(" ")
            found.setdefault(name, []).append(value.strip())
    return found


def test_rendered_sign_list_is_the_default_list_plus_list_unsubscribe_post() -> None:
    found = directives(render_role("opendkim/opendkim.conf.j2", CFG, SECRETS))
    assert found["SignHeaders"] == [",".join([*LIBOPENDKIM_DEFAULT_SIGN_HEADERS, "List-Unsubscribe-Post"])]
    assert found["OversignHeaders"] == ["From"]


NEWSLETTER = """\
From: Example News <newsletter@news.example.test>
To: reader@reader.example.test
Subject: New episode
Date: Wed, 09 Dec 2026 18:00:00 +0000
Message-ID: <newsletter-1@news.example.test>
MIME-Version: 1.0
Content-Type: text/plain; charset=utf-8
List-Unsubscribe: <https://news.example.test/newsletter/unsubscribe/token-1/>
List-Unsubscribe-Post: List-Unsubscribe=One-Click
Precedence: bulk

A new episode is out.
"""

SYSTEM = """\
From: system@news.example.test
To: admin@reader.example.test
Subject: [Django] ERROR: synthetic
Date: Wed, 09 Dec 2026 18:00:00 +0000
Message-ID: <system-1@news.example.test>
MIME-Version: 1.0
Content-Type: text/plain; charset=utf-8

Synthetic traceback.
"""

# One instance of every default field, plus Sender (not on the default list).
CONTROL = (
    "\n".join(
        f"{name}: {value}"
        for name, value in (
            ("From", "system@news.example.test"),
            ("Sender", "system@news.example.test"),
            ("Reply-To", "replies@news.example.test"),
            ("To", "admin@reader.example.test"),
            ("Cc", "other@reader.example.test"),
            ("Subject", "control"),
            ("Date", "Wed, 09 Dec 2026 18:00:00 +0000"),
            ("Message-ID", "<control-1@news.example.test>"),
            ("In-Reply-To", "<control-0@news.example.test>"),
            ("References", "<control-0@news.example.test>"),
            ("Resent-Date", "Wed, 09 Dec 2026 18:01:00 +0000"),
            ("Resent-From", "system@news.example.test"),
            ("Resent-Sender", "system@news.example.test"),
            ("Resent-To", "admin@reader.example.test"),
            ("Resent-Cc", "other@reader.example.test"),
            ("List-Id", "<control.news.example.test>"),
            ("List-Unsubscribe", "<mailto:unsubscribe@news.example.test>"),
            ("List-Help", "<mailto:help@news.example.test>"),
            ("List-Subscribe", "<mailto:subscribe@news.example.test>"),
            ("List-Post", "<mailto:post@news.example.test>"),
            ("List-Owner", "<mailto:owner@news.example.test>"),
            ("List-Archive", "<https://news.example.test/archive/>"),
            ("MIME-Version", "1.0"),
            ("Content-Type", "text/plain; charset=utf-8"),
        )
    )
    + "\n\nControl body.\n"
)

# miltertest plays the MTA: connection from a trusted host, one message, then
# print the header OpenDKIM inserts at end of message.
MILTER_SCRIPT = """\
local conn = assert(mt.connect(SOCKET))
assert(mt.conninfo(conn, "localhost", "127.0.0.1") == nil)
assert(mt.mailfrom(conn, "relay@news.example.test") == nil)
assert(mt.rcptto(conn, "reader@reader.example.test") == nil)
local file = assert(io.open(MSG))
local head, body = true, {}
for line in file:lines() do
  if head and line == "" then head = false
  elseif head then
    local name, value = line:match("^([^:]+):%s?(.*)$")
    assert(mt.header(conn, name, value) == nil)
  else body[#body + 1] = line .. "\\r\\n" end
end
assert(mt.eoh(conn) == nil)
assert(mt.bodystring(conn, table.concat(body)) == nil)
assert(mt.eom(conn) == nil)
assert(mt.eom_check(conn, MT_HDRINSERT, "DKIM-Signature"), "no DKIM-Signature inserted")
io.write("DKIM-Signature: " .. mt.getheader(conn, "DKIM-Signature", 0) .. "\\n")
mt.disconnect(conn)
"""

# Verifies each signed message with dkimpy against the throwaway key only.
VERIFY_SCRIPT = """\
import json, sys
import dkim
from dkim.util import parse_tag_value
work = sys.argv[1]
text = open(f"{work}/mail.txt").read()
record = "".join(text.split('"')[1::2]).encode()
def dns(name, timeout=5):
    assert name == b"mail._domainkey.news.example.test.", name
    return record
result = {}
for name in sys.argv[2:]:
    signature = open(f"{work}/{name}.sig", "rb").read()
    message = open(f"{work}/{name.split('-', 1)[1]}.eml", "rb").read()
    signed = (signature + message).replace(b"\\n", b"\\r\\n")
    tags = parse_tag_value(b"".join(signature.split(b":", 1)[1].split()))
    names = [field.strip().decode() for field in tags[b"h"].split(b":")]
    result[name] = {"verified": dkim.verify(signed, dnsfunc=dns), "h": names}
print(json.dumps(result))
"""

NAME = "/ops-deploy-mail-backend-opendkim-20261209"
PORTS = {"baseline": 8891, "rendered": 8892}


def for_fixture(conf: str, work: str, port: int) -> str:
    """The rendered file with only its paths, socket and daemon handling moved into ``work``."""

    replaced = {
        "Syslog": "no",
        "KeyTable": f"{work}/key.table",
        "SigningTable": f"refile:{work}/signing.table",
        "ExternalIgnoreList": f"{work}/trusted.hosts",
        "InternalHosts": f"{work}/trusted.hosts",
        "Socket": f"inet:{port}@127.0.0.1",
        "PidFile": f"{work}/opendkim-{port}.pid",
        "AutoRestart": "no",
    }
    lines = []
    for line in conf.splitlines():
        name = line.split(" ", 1)[0]
        if name in replaced:
            line = f"{name} {replaced.pop(name)}"
        lines.append(line)
    assert not replaced, replaced
    return "\n".join(lines) + "\n"


class Fixture:
    def __init__(self, identifier: str) -> None:
        binary = shutil.which("docker")
        assert binary is not None
        self.binary = binary
        assert re.fullmatch(r"[0-9a-f]{64}", identifier)
        self.identifier = identifier
        info = json.loads(self.docker("container", "inspect", identifier).stdout)[0]
        # Only the owned, isolated fixture: no network, mounts, ports, devices or privileges.
        assert info["Name"] == NAME
        assert info["State"]["Running"]
        assert info["Config"]["Labels"]["ops-deploy.fixture"] == "mail-backend-opendkim"
        # The effective mounts, including volumes an image declares.
        assert not info["Mounts"]
        host = info["HostConfig"]
        assert host["NetworkMode"] == "none"
        assert host["Privileged"] is False
        assert not host["Binds"]
        assert not host.get("Mounts")
        assert not host["PortBindings"]
        assert not host["Devices"]
        assert not host["CapAdd"]
        assert self.sh("dpkg-query -W -f='${Version}' opendkim").startswith("2.11.")

    def docker(self, *args: str, stdin: str | None = None) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [self.binary, *args], input=stdin, capture_output=True, text=True, check=True, timeout=300
        )

    def sh(self, command: str, stdin: str | None = None) -> str:
        return self.docker("exec", "-i", self.identifier, "sh", "-c", command, stdin=stdin).stdout.strip()

    def write(self, path: str, content: str) -> None:
        self.sh(f"cat > {path}", stdin=content)


@pytest.mark.skipif(
    not os.environ.get("MAIL_BACKEND_OPENDKIM_DOCKER_CONTAINER"), reason="no explicitly owned OpenDKIM Docker fixture"
)
def test_signature_covers_both_unsubscribe_fields_and_keeps_the_default_fields() -> None:
    fixture = Fixture(os.environ["MAIL_BACKEND_OPENDKIM_DOCKER_CONTAINER"])
    # Not below the world-writable /tmp: OpenDKIM's RequireSafeKeys would refuse the key.
    work = f"/srv/opendkim-{uuid.uuid4().hex}"
    rendered = render_role("opendkim/opendkim.conf.j2", CFG, SECRETS)
    baseline = "\n".join(line for line in rendered.splitlines() if not line.startswith("SignHeaders"))
    fixture.sh(f"mkdir -m 0755 {work}")
    try:
        key_table = render_role("opendkim/key.table.j2", CFG, SECRETS)
        fixture.write(f"{work}/key.table", key_table.replace("/etc/opendkim/keys/news.example.test", work))
        fixture.write(f"{work}/signing.table", render_role("opendkim/signing.table.j2", CFG, SECRETS))
        fixture.write(f"{work}/trusted.hosts", "127.0.0.1\n::1\nlocalhost\n")
        for variant, conf in (("baseline", baseline), ("rendered", rendered)):
            fixture.write(f"{work}/{variant}.conf", for_fixture(conf, work, PORTS[variant]))
        for name, message in (("newsletter", NEWSLETTER), ("system", SYSTEM), ("control", CONTROL)):
            fixture.write(f"{work}/{name}.eml", message)
        fixture.write(f"{work}/sign.lua", MILTER_SCRIPT)
        fixture.write(f"{work}/verify.py", VERIFY_SCRIPT)
        fixture.sh(
            f"cd {work} && opendkim-genkey -b 2048 -d news.example.test -s mail -D {work}"
            f" && chown -R opendkim:opendkim {work} && chmod 0600 {work}/mail.private"
        )
        names = []
        for variant in PORTS:
            pid = f"{work}/opendkim-{PORTS[variant]}.pid"
            fixture.sh(
                f"opendkim -n -x {work}/{variant}.conf && opendkim -x {work}/{variant}.conf"
                f" && for i in $(seq 50); do [ -s {pid} ] && exit 0; sleep 0.2; done; exit 1"
            )
        for variant, port in PORTS.items():
            for message in ("newsletter", "system", "control"):
                name = f"{variant}-{message}"
                fixture.sh(
                    f"miltertest -D SOCKET=inet:{port}@127.0.0.1 -D MSG={work}/{message}.eml"
                    f" -s {work}/sign.lua > {work}/{name}.sig"
                )
                names.append(name)
        result = json.loads(fixture.sh(f"python3 -I {work}/verify.py {work} {' '.join(names)}"))
    finally:
        # Stop both daemons by their PIDs and wait until they have released their ports.
        fixture.sh(
            f"for p in {work}/opendkim-*.pid; do [ -s $p ] || continue; pid=$(cat $p); kill $pid;"
            " for i in $(seq 50); do kill -0 $pid 2>/dev/null || break; sleep 0.2; done; done;"
            f" rm -rf {work}"
        )

    assert all(entry["verified"] for entry in result.values()), result
    signed = {name: [field.lower() for field in entry["h"]] for name, entry in result.items()}
    # The gap the SignHeaders line closes: the default list lacks List-Unsubscribe-Post.
    assert "list-unsubscribe" in signed["baseline-newsletter"]
    assert "list-unsubscribe-post" not in signed["baseline-newsletter"]
    assert signed["rendered-newsletter"].count("list-unsubscribe") == 1
    assert signed["rendered-newsletter"].count("list-unsubscribe-post") == 1
    # Ordinary mail keeps exactly the fields it was signed with before.
    assert signed["rendered-system"] == signed["baseline-system"] == ["from", "to", "subject", "date", "from"]
    assert signed["rendered-control"] == signed["baseline-control"]
    assert set(signed["baseline-control"]) == {field.lower() for field in LIBOPENDKIM_DEFAULT_SIGN_HEADERS}
