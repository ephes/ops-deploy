"""Print the version and SHA-256 (and Go version) a Zulip release asks for one tool.

tool-pin.py <release directory> <tool> <architecture>
"""

import re
import sys
from pathlib import Path


def pin(release: Path, tool: str, arch: str) -> tuple[str, ...]:
    if tool in ("uv", "node"):
        text = (release / "scripts/lib" / f"install-{tool}").read_text()
        version = re.search(r"^version=(\S+)$", text, re.M)
        if tool == "uv":
            sha = re.search(rf"\[{arch}\]=([0-9a-f]{{64}})", text)
        else:
            sha = re.search(rf"linux-{arch}\b.*?sha256=([0-9a-f]{{64}})", text, re.S)
        found: tuple[re.Match[str] | None, ...] = (version, sha)
    else:
        text = (release / "puppet/zulip/manifests/common.pp").read_text()
        entry = re.search(rf"^    '{re.escape(tool)}' => \{{\n(.*?)^    \}},", text, re.M | re.S)
        if entry is None:
            raise SystemExit(f"tool-pin: the release does not name {tool}")
        body = entry[1]
        name = {"x86_64": "amd64"}.get(arch, arch)
        single = re.search(r"'sha256'\s*=> '([0-9a-f]{64})'", body)
        found = (
            re.search(r"'version'\s*=> '([^']+)'", body),
            single or re.search(rf"'{name}'\s*=> '([0-9a-f]{{64}})'", body),
        )
        if tool == "go-camo":
            found += (re.search(r"'goversion'\s*=> '([^']+)'", body),)
    if None in found:
        raise SystemExit(f"tool-pin: cannot read the pin of {tool} for {arch}")
    return tuple(match[1] for match in found if match)


if __name__ == "__main__":
    print(*pin(Path(sys.argv[1]), sys.argv[2], sys.argv[3]))
