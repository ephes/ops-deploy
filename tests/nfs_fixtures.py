"""Syntactically valid PEM blocks for the NFS/tlshd tests (not real keys or certificates)."""

from __future__ import annotations

from pydantic import SecretStr

from ops_deploy.base.tlshd import TlshdConfig


def block(label: str, filler: str) -> str:
    body = "\n".join([f"MII{filler}" + "A" * 61] * 3)
    return f"-----BEGIN {label}-----\n{body}\n-----END {label}-----\n"


CA = block("CERTIFICATE", "Bca")
SERVER_CERT = block("CERTIFICATE", "Bsv")
CLIENT_CERT = block("CERTIFICATE", "Bcl")
# The key filler is a marker the leak assertions search for.
KEY_MARKER = "KeyMarkerZq"
KEY = block("PRIVATE" + " KEY", KEY_MARKER)


def tls(role: str = "server") -> TlshdConfig:
    return TlshdConfig.model_validate(
        {
            "role": role,
            "ca_certificate": CA,
            "certificate": SERVER_CERT if role == "server" else CLIENT_CERT,
            "private_key": SecretStr(KEY),
        }
    )


def tlshd_trust_converged() -> dict[str, object]:
    """Fake responses: the trust directory and bundle in place, the running tlshd has the directory bind."""

    from ops_deploy.base.tlshd import TRUST_BUNDLE, TRUST_DIR, pem
    from tests import fakehost

    return {
        **fakehost.directory(TRUST_DIR),
        **fakehost.file(TRUST_BUNDLE, pem(CA)),
        "then echo bound; else echo unbound; fi": ["bound"],
    }
