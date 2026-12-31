"""``zulip-release``: what it cleans away, and that every broken update has a way back."""

from __future__ import annotations

import re
import subprocess
from pathlib import Path

import pytest

from ops_deploy.services.zulip.deploy import FILES

SCRIPT = (FILES / "zulip-release.sh").read_text()


def functions(*names: str) -> str:
    found = [re.search(rf"^{name}\(\) \{{.*?^\}}$|^{name}\(\) \{{.*\}}$", SCRIPT, re.M | re.S) for name in names]
    return "\n".join(match[0] for match in found if match)


def test_clean_keeps_what_a_link_leads_to(tmp_path: Path) -> None:
    root = tmp_path.resolve()
    for name in ("2026-01-01-00-00-00", "2026-02-01-00-00-00", "2026-03-01-00-00-00", ".build.abc"):
        (root / name).mkdir()
        (root / name / "file").write_text("x")
    (root / "13.4").symlink_to("2026-02-01-00-00-00")
    (root / "13.5").symlink_to("2026-03-01-00-00-00")
    (root / "current").symlink_to(root / "13.5")
    (root / "last").symlink_to(root / "13.4")

    script = f"set -euo pipefail\nRELEASES={root}\n{functions('clean')}\nclean"
    subprocess.run(["bash", "-c", script], check=True)

    assert sorted(path.name for path in root.iterdir()) == [
        "13.4",
        "13.5",
        "2026-02-01-00-00-00",
        "2026-03-01-00-00-00",
        "current",
        "last",
    ]


def test_links_name_the_version(tmp_path: Path) -> None:
    root = tmp_path.resolve()
    (root / "2026-03-01-00-00-00").mkdir()
    (root / "13.5").symlink_to("2026-03-01-00-00-00")
    (root / "current").symlink_to(root / "13.5")
    script = f"set -euo pipefail\nRELEASES={root}\n{functions('linked')}\nlinked current; linked last"
    result = subprocess.run(["bash", "-c", script], check=True, capture_output=True, text=True)
    assert result.stdout.splitlines()[0] == "13.5"
    assert result.stdout.strip().splitlines() == ["13.5"]


UPLOAD = """\
    url = get_signed_upload_url(path_id, filename, force_download=force_download)
    assert url.startswith("https://")
    parsed_url = urlsplit(url)
    assert parsed_url.hostname is not None
    escaped_path_parts = parsed_url.hostname + quote(parsed_url.path) + "?" + parsed_url.query

"""
INTERNAL = "    set $download_url https://$s3_hostname/$s3_path;\n    proxy_set_header Host $s3_hostname;\n"


def test_the_s3_endpoint_may_be_without_tls_and_have_a_port(tmp_path: Path) -> None:
    upload = tmp_path / "zerver/views/upload.py"
    internal = tmp_path / "puppet/zulip/files/nginx/zulip-include-frontend/uploads-internal.conf"
    for file in (upload, internal):
        file.parent.mkdir(parents=True)
    stubs = f'die() {{ echo "$1" >&2; exit 1; }}\n{functions("rewrite", "allow_s3_endpoint")}'

    def run() -> int:
        command = ["bash", "-euo", "pipefail", "-c", f"{stubs}\nallow_s3_endpoint"]
        return subprocess.run(command, cwd=tmp_path, capture_output=True).returncode

    upload.write_text(UPLOAD)
    internal.write_text(INTERNAL)
    for _ in range(2):
        assert run() == 0
        assert upload.read_text() == UPLOAD.replace('("https://")', '(settings.S3_ENDPOINT_URL or "https://")').replace(
            "parsed_url.hostname + ", "parsed_url.netloc + "
        )
        assert internal.read_text() == INTERNAL.replace("https://", "$s3_scheme://")
        assert [path.name for path in upload.parent.iterdir()] == ["upload.py"]

    internal.write_text(INTERNAL.replace("https://$s3_hostname", "https:$s3_hostname"))
    assert run() == 1
    internal.write_text(INTERNAL)
    upload.write_text(UPLOAD.replace("parsed_url.hostname + quote", "host + quote"))
    assert run() == 1


def test_other_lines_in_a_release_stop_it_before_zulip_stops() -> None:
    assert "allow_s3_endpoint" in functions("install_server")
    assert "install_server" in functions("build")
    switch = functions("switch")
    assert switch.index("update_server") < switch.index("stop_all")


# `mv -T` is GNU's; everything that touches the system only says what it would do.
STUBS = """
mv() { if [ "$1" = -T ]; then rm -f "$3"; command mv "$2" "$3"; else command mv "$@"; fi; }
sql() { echo 1; }
as_postgres() { echo "dump of $(linked current)"; }
as_zulip() { :; }
create_database() { :; }
build_nginx() { :; }
update_server() { :; }
systemctl() { echo "systemctl $1"; }
migrate() { [ "${FAIL:-}" != migrate ]; }
start_all() {
    rm -f $STATE/stopped
    [ "${FAIL:-}" != health ] || die "no health"
    echo "healthy $(linked current)"
}
check_dump() { grep "dump of" "$1" >/dev/null || die "no dump of Zulip"; }
replace_database() {
    echo "$2" > $STATE/incomplete
    [ "${FAIL:-}" != replace ] || die "pg_restore"
    echo "database from: $(cat "$1")"
}
"""


class Host:
    def __init__(self, root: Path) -> None:
        self.releases, self.state = root / "deployments", root / "state"
        self.state.mkdir()
        for version in ("13.4", "13.5", "13.6"):
            self.prepare(version)
        (self.releases / "current").symlink_to(self.releases / "13.4")
        head = re.sub(r"^RELEASES=.*$", f"RELEASES={self.releases}", SCRIPT.split("\ncommand=${1:-}\n")[0], flags=re.M)
        self.script = re.sub(r"^STATE=.*$", f"STATE={self.state}", head, flags=re.M) + STUBS

    def prepare(self, version: str) -> None:
        built = self.releases / f"built-{version}/.ops-deploy"
        built.mkdir(parents=True, exist_ok=True)
        (built / "ready").write_text("sha")
        if not (self.releases / version).is_symlink():
            (self.releases / version).symlink_to(f"built-{version}")

    def run(self, command: str, fail: str = "") -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["bash", "-c", f"FAIL={fail}\n{self.script}\n{command}"], capture_output=True, text=True, check=False
        )

    @property
    def current(self) -> str:
        return (self.releases / "current").readlink().name

    def stops_at_boot(self) -> bool:
        return (self.state / "stopped").exists()


@pytest.fixture
def host(tmp_path: Path) -> Host:
    return Host(tmp_path.resolve())


def test_update_and_way_back(host: Host) -> None:
    assert host.run("switch 13.5").returncode == 0
    assert host.current == "13.5"
    assert not host.stops_at_boot()
    back = host.run("back 13.4")
    assert "database from: dump of 13.4" in back.stdout
    assert host.current == "13.4"
    assert not host.stops_at_boot()


def test_a_release_that_does_not_get_healthy_can_go_back(host: Host) -> None:
    assert host.run("switch 13.5", fail="health").returncode == 1
    assert host.current == "13.5"
    back = host.run("back 13.4")
    assert back.returncode == 0, back.stderr
    assert "database from: dump of 13.4" in back.stdout
    assert host.current == "13.4"


def test_after_a_broken_migration_only_this_version_or_the_way_back(host: Host) -> None:
    assert host.run("switch 13.5", fail="migrate").returncode == 1
    assert host.current == "13.4"
    assert host.stops_at_boot()
    clean = (host.state / "before-13.5.dump").read_text()
    for other in ("13.4", "13.6"):
        refused = host.run(f"switch {other}")
        assert refused.returncode == 1
        assert "deploy 13.5 again" in refused.stderr
        assert "systemctl" not in refused.stdout
    assert host.run("switch 13.5").returncode == 0
    assert (host.state / "before-13.5.dump").read_text() == clean
    assert host.current == "13.5"
    assert not host.stops_at_boot()


@pytest.mark.parametrize("killed", [False, True])
def test_a_switch_that_broke_off_before_the_dump_costs_nothing(host: Host, *, killed: bool) -> None:
    assert host.run("switch 13.5").returncode == 0
    host.prepare("13.6")
    # `kill -9` stands for a reboot: no trap runs.
    broken = host.run("start_helpers() { " + ("kill -9 $$" if killed else "false") + "; }; switch 13.6")
    assert broken.returncode != 0
    assert host.stops_at_boot() == killed
    back = host.run("back 13.5")
    assert back.returncode == 0, back.stderr
    assert "database from" not in back.stdout
    assert host.current == "13.5"
    assert not host.stops_at_boot()
    assert host.run("switch 13.6").returncode == 0
    assert (host.state / "before-13.6.dump").read_text() == "dump of 13.5\n"


def test_after_a_broken_restore_nothing_starts_on_its_database(host: Host, tmp_path: Path) -> None:
    assert host.run("switch 13.5").returncode == 0
    host.prepare("13.6")
    host.run("start_helpers() { kill -9 $$; }; switch 13.6")
    (tmp_path / "dump").write_text("dump of an old backup")
    assert host.run(f"restore {tmp_path / 'dump'}", fail="replace").returncode == 1
    for command in ("switch 13.6", "back 13.5"):
        assert host.run(command).returncode == 1
        assert host.stops_at_boot()
    assert host.run(f"restore {tmp_path / 'dump'}").returncode == 0
    assert not host.stops_at_boot()


def test_after_a_broken_way_back_only_the_way_back(host: Host) -> None:
    assert host.run("switch 13.5", fail="migrate").returncode == 1
    assert host.run("back 13.4", fail="replace").returncode == 1
    assert "incomplete" in host.run("switch 13.5").stderr
    assert host.stops_at_boot()
    assert "database from: dump of 13.4" in host.run("back 13.4").stdout
    assert not host.stops_at_boot()
    assert host.run("switch 13.5").returncode == 0


def test_a_way_back_that_breaks_off_after_the_database(host: Host) -> None:
    assert host.run("switch 13.5").returncode == 0
    assert host.run("build_nginx() { return 1; }; back 13.4").returncode == 1
    # The database is the old one, the release still the new one.
    assert host.current == "13.5"
    assert host.run("back 13.5").returncode == 1
    assert host.stops_at_boot()
    assert host.run('rm() { [[ $* != *incomplete ]] || kill -9 $$; command rm "$@"; }; back 13.4').returncode != 0
    assert host.current == "13.4"
    assert host.run("back 13.4").returncode == 0
    assert host.current == "13.4"
    assert not host.stops_at_boot()


def test_the_mark_comes_before_the_first_change_of_the_database() -> None:
    lines = functions("replace_database").splitlines()
    mark = next(number for number, line in enumerate(lines) if "> $STATE/incomplete" in line)
    assert mark < next(number for number, line in enumerate(lines) if "sql " in line)


def test_a_wrong_file_does_not_stop_zulip(host: Host, tmp_path: Path) -> None:
    (tmp_path / "backup.tar.gz").write_text("not a dump")
    refused = host.run(f"restore {tmp_path / 'backup.tar.gz'}")
    assert refused.returncode == 1
    assert "systemctl" not in refused.stdout
    assert not host.stops_at_boot()
