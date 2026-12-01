"""``tlshd`` (``ktls-utils``) for NFS over RPC-with-TLS, trusting one private CA only.

The kernel does RPC-with-TLS itself; ``tlshd`` performs the TLS handshake of
every new connection and hands the session to kernel TLS. ``tlshd`` 0.9 (the
only noble version) has no trust-store option and checks peers against the
system CA bundle, so stock it would accept a certificate from any public CA. A
drop-in binds the directory ``/etc/tlshd/trust`` (holding only
``ca-certificates.crt``, the private CA) over ``/etc/ssl/certs`` in
``tlshd``'s own mount namespace: ``tlshd`` alone sees a bundle holding only
that CA, the system bundle stays untouched. The directory, not the bundle file:
``update-ca-certificates`` replaces the file by a rename, and the kernel then
drops a bind on the old file in every namespace, so tlshd fell back to the
public bundle after each ``ca-certificates`` update. ``/etc/ssl/certs`` itself
is never replaced. Key files must be regular files (``tlshd`` refuses
symlinks). See ``docs/base.md#tlshd``.
"""

from __future__ import annotations

import re
import shlex
from io import StringIO
from typing import Literal

from pydantic import SecretStr, field_validator, model_validator
from pyinfra.api import deploy
from pyinfra.operations import files, server, systemd
from pyinfra.operations.util import any_changed

from ops_deploy.base._common import RoleConfig, require_linux, require_systemd
from ops_deploy.base._packages import install_packages
from ops_deploy.core.secrets import SecretContent
from ops_deploy.helpers.checks import mark_read_only
from ops_deploy.helpers.probes import probe
from ops_deploy.helpers.systemd import UNIT_DIR
from ops_deploy.ops import secret_file

SERVICE = "tlshd.service"
PACKAGE = "ktls-utils"
CONFIG_PATH = "/etc/tlshd.conf"
TLSHD_DIR = "/etc/tlshd"
CA_PATH = f"{TLSHD_DIR}/nfs-ca.pem"
SYSTEM_CERTS_DIR = "/etc/ssl/certs"
SYSTEM_BUNDLE = f"{SYSTEM_CERTS_DIR}/ca-certificates.crt"
# Bound over SYSTEM_CERTS_DIR for tlshd only; holds the private CA as the bundle.
TRUST_DIR = f"{TLSHD_DIR}/trust"
TRUST_BUNDLE = f"{TRUST_DIR}/ca-certificates.crt"
DROPIN_DIR = str(UNIT_DIR / f"{SERVICE}.d")
DROPIN_PATH = f"{DROPIN_DIR}/trust.conf"
HEADER = "# Managed by ops-deploy base.tlshd; local changes are overwritten.\n"

_BASE64_LINES = r"(?:[A-Za-z0-9+/=]+\n)+"
_CERTIFICATE = re.compile(rf"-----BEGIN CERTIFICATE-----\n{_BASE64_LINES}-----END CERTIFICATE-----")
# PKCS#8, SEC1 (EC) or PKCS#1 (RSA), unencrypted: tlshd has no passphrase.
_PRIVATE_KEY = re.compile(rf"-----BEGIN ((?:EC |RSA )?)PRIVATE KEY-----\n{_BASE64_LINES}-----END \1PRIVATE KEY-----")


def pem(text: str) -> str:
    """The file content: the block without surrounding whitespace, one final newline."""

    return text.strip() + "\n"


class TlshdConfig(RoleConfig):
    """One side of the handshake: its certificate and key, and the CA that signed the peer's."""

    role: Literal["server", "client"]
    # PEM, the private CA: the only trust anchor tlshd gets.
    ca_certificate: str
    # PEM, this host's leaf certificate.
    certificate: str
    # PEM, this host's private key; only ever written with secret_file.
    private_key: SecretStr

    @field_validator("ca_certificate", "certificate")
    @classmethod
    def _one_certificate(cls, value: str) -> str:
        if not _CERTIFICATE.fullmatch(value.strip()):
            raise ValueError("must be exactly one PEM certificate")
        return value

    @field_validator("private_key")
    @classmethod
    def _one_private_key(cls, value: SecretStr) -> SecretStr:
        # The message never names the value.
        if not _PRIVATE_KEY.fullmatch(value.get_secret_value().strip()):
            raise ValueError("must be exactly one unencrypted PEM private key")
        return value

    @model_validator(mode="after")
    def _ca_is_not_the_leaf(self) -> TlshdConfig:
        if pem(self.ca_certificate) == pem(self.certificate):
            raise ValueError("the CA certificate and the leaf certificate must differ")
        return self

    @property
    def certificate_path(self) -> str:
        return f"{TLSHD_DIR}/{self.role}.pem"

    @property
    def key_path(self) -> str:
        return f"{TLSHD_DIR}/{self.role}.key"


def render_config(cfg: TlshdConfig) -> str:
    """``/etc/tlshd.conf``: only this side's section, no debug logging."""

    return (
        f"{HEADER}[authenticate.{cfg.role}]\nx509.certificate={cfg.certificate_path}\nx509.private_key={cfg.key_path}\n"
    )


def render_dropin() -> str:
    return f"{HEADER}[Service]\nBindReadOnlyPaths={TRUST_DIR}:{SYSTEM_CERTS_DIR}\n"


def _dir_bound(pid: str) -> str:
    """Shell test: ``/etc/ssl/certs`` of the process ``pid`` is the directory ``/etc/tlshd/trust``.

    Device and inode through ``/proc/<pid>/root`` (its mount namespace): any
    other mount there, or none (the old file bind), does not match.
    """

    seen = f'"/proc/{pid}/root"{SYSTEM_CERTS_DIR}'
    # Both stats must succeed: two empty outputs must not compare equal.
    return (
        f"{{ seen=$(stat -L -c %d:%i {seen}) && want=$(stat -L -c %d:%i {TRUST_DIR}) && "
        '[ -n "$seen" ] && [ "$seen" = "$want" ]; }'
    )


def _main_pid() -> str:
    return f"pid=$(systemctl show -p MainPID --value {shlex.quote(SERVICE)})"


def bind_probe_command() -> str:
    """Prints ``bound`` when the running tlshd has the directory bind, else ``unbound``.

    A run that wrote the new drop-in but died before the restart leaves the
    old file bind running: the files then match, so only this probe restarts it.
    """

    running = f'[ "$pid" -gt 0 ] 2>/dev/null && {_dir_bound("$pid")}'
    return f"{_main_pid()}; if {running}; then echo bound; else echo unbound; fi"


def trust_check_command() -> str:
    """The running tlshd has the directory bind, and its system bundle is the private CA file.

    Read through ``/proc/<pid>/root``, which resolves in tlshd's mount
    namespace; ``nfs_tls_status`` reports the same comparison periodically.
    """

    return (
        f'{_main_pid()} && [ "$pid" -gt 0 ] && {_dir_bound("$pid")} && '
        f'cmp -s "/proc/$pid/root"{shlex.quote(SYSTEM_BUNDLE)} {shlex.quote(CA_PATH)} || '
        f'{{ echo "tlshd does not see {TRUST_DIR} as {SYSTEM_CERTS_DIR} with {CA_PATH} as its bundle" >&2; exit 1; }}'
    )


def tlshd_operations(cfg: TlshdConfig) -> None:
    """The tlshd operations, for use inside another ``@deploy`` (the NFS deploys)."""

    require_linux("tlshd")
    require_systemd("tlshd")
    install_packages([PACKAGE], what="tlshd")
    files.directory(name=f"Ensure {TLSHD_DIR}", path=TLSHD_DIR, user="root", group="root", mode="0755")
    files.directory(name=f"Ensure {TRUST_DIR}", path=TRUST_DIR, user="root", group="root", mode="0755")
    # secret_file for all four: atomic, and it refuses a symlink or other
    # non-regular file in place. The certificates are public; the key is not.
    written = [
        secret_file(
            name=f"Install {CA_PATH}",
            path=CA_PATH,
            content=SecretContent(pem(cfg.ca_certificate)),
            user="root",
            group="root",
            mode="0644",
        ),
        secret_file(
            name=f"Install {TRUST_BUNDLE}",
            path=TRUST_BUNDLE,
            content=SecretContent(pem(cfg.ca_certificate)),
            user="root",
            group="root",
            mode="0644",
        ),
        secret_file(
            name=f"Install {cfg.certificate_path}",
            path=cfg.certificate_path,
            content=SecretContent(pem(cfg.certificate)),
            user="root",
            group="root",
            mode="0600",
        ),
        secret_file(
            name=f"Install {cfg.key_path}",
            path=cfg.key_path,
            content=SecretContent(pem(cfg.private_key.get_secret_value())),
            user="root",
            group="root",
            mode="0600",
        ),
        files.put(
            name=f"Install {CONFIG_PATH}",
            src=StringIO(render_config(cfg)),
            dest=CONFIG_PATH,
            user="root",
            group="root",
            mode="0644",
        ),
    ]
    files.directory(name=f"Ensure {DROPIN_DIR}", path=DROPIN_DIR, user="root", group="root", mode="0755")
    dropin = files.put(
        name=f"Install {SERVICE} trust drop-in",
        src=StringIO(render_dropin()),
        dest=DROPIN_PATH,
        user="root",
        group="root",
        mode="0644",
    )
    # Planned before the restart: does the running tlshd already have the directory bind?
    bound = (probe(bind_probe_command(), name=f"{SERVICE} trust directory bind") or "").strip() == "bound"
    # Also when unbound: a run that died between the drop-in and the reload
    # leaves systemd with the old drop-in cached.
    systemd.daemon_reload(name=f"Reload systemd for {SERVICE}", _if=lambda: not bound or dropin.did_change())
    systemd.service(name=f"Enable {SERVICE}", service=SERVICE, running=None, enabled=True)
    # The package starts tlshd on install, before its configuration exists:
    # restart whenever a file it reads changed, also right after the install,
    # and whenever the running tlshd lacks the directory bind (an older drop-in
    # still in effect, or a stopped tlshd).
    changed = any_changed(dropin, *written)
    server.shell(
        name=f"Restart {SERVICE}",
        commands=[f"systemctl restart {SERVICE}"],
        _if=lambda: not bound or changed(),
    )
    systemd.service(name=f"Start {SERVICE}", service=SERVICE, running=True)
    mark_read_only(server.shell(name=f"Check {SERVICE} trusts {CA_PATH} only", commands=[trust_check_command()]))


@deploy("tlshd for NFS over TLS")
def deploy_tlshd(cfg: TlshdConfig) -> None:
    tlshd_operations(cfg)
