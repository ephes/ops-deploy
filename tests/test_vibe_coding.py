"""vibe_coding: config, rendering, the role's edits and plans on fake hosts.

The real-host behaviour (Ansible first, then pyinfra; fresh host; drift and
sshd rollback) is covered by ``tests/test_vibe_coding_docker.py``.
"""

from __future__ import annotations

import base64
import os
import shlex
import shutil
import subprocess
from pathlib import Path, PurePosixPath
from typing import Any

import pytest

from ops_deploy.base import ShellBasicsConfig
from ops_deploy.core.config import ConfigValidationError
from ops_deploy.core.git_source import GitSourceError
from ops_deploy.core.secrets import SecretRef, SecretValues
from ops_deploy.services.vibe_coding import (
    Dotfiles,
    VibeCodingConfig,
    blockinfile,
    deploy_vibe_coding,
    known_hosts,
    prepare_dotfiles,
    render,
    sshd_block,
)
from ops_deploy.services.vibe_coding import host_scripts as scripts
from ops_deploy.services.vibe_coding.render import GITHUB_KEY, SSHD_MARKER
from ops_deploy.testing import run_deploy_fake
from tests import fakehost
from tests.fakehost import LINUX

KEY = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAISyntheticVibeCodingKey000000000000000 vibe@example.invalid"
HOME = "/mnt/cryptdata/vibe"
SOURCE = f"{HOME}/.local/share/chezmoi"
REPO = "git@github.com:example/dotfiles.git"
COMMIT = "1" * 40
TOKEN = "gho_" + "SyntheticFakeHostToken0000000000000000"  # pragma: allowlist secret
PACKAGE_TEMPLATES = Path(__file__).parents[1] / "src/ops_deploy/services/vibe_coding/templates"
SSHD_BASE = "Include /etc/ssh/sshd_config.d/*.conf\nKbdInteractiveAuthentication no\nUsePAM yes\n"


def dotfiles(tmp_path: Path) -> Dotfiles:
    bundle = tmp_path / "dotfiles.bundle"
    bundle.write_bytes(b"# v2 git bundle\n")
    return Dotfiles(repo=REPO, bundle=bundle, branch="main", commit=COMMIT)


def cfg(tmp_path: Path, **overrides: Any) -> VibeCodingConfig:
    fields: dict[str, Any] = {"ssh_authorized_keys": (KEY,), "dotfiles": dotfiles(tmp_path)}
    fields.update(overrides)
    return VibeCodingConfig(**fields)


def secrets(username: str = "octo", token: str = TOKEN) -> SecretValues:
    return SecretValues(SecretRef("secrets/test/vibe-coding.yml"), {"github_username": username, "github_token": token})


def present(content: str) -> list[str]:
    return ["present", base64.b64encode(content.encode()).decode()]


def converged(config: VibeCodingConfig, **extra: Any) -> dict[str, Any]:
    """Fake responses for a host the deploy (or the role) fully converged."""

    home = str(config.home)
    sshd = blockinfile(SSHD_BASE, sshd_block("vibe"), SSHD_MARKER)
    known = GITHUB_KEY + "\n"
    responses: dict[str, Any] = {
        **LINUX,
        "uname -m": ["x86_64"],
        "u=vibe; g=vibe": [
            "group=yes",
            "groupgid=1001",
            "user=yes",
            f"passwd=vibe:x:1001:1001::{home}:/usr/bin/fish",
            "locked=yes",
            "pwmatch=yes",
            "members=",
        ],
        "cat /etc/passwd | cut": [
            "root:x:0:0:root:/root:/usr/bin/fish|root|root||!",
            f"vibe:x:1001:1001::{home}:/usr/bin/fish|vibe|vibe||!",
        ],
        "awk '/^nameserver/": ["192.168.178.1"],
        "/usr/local/bin/chezmoi --version": ["chezmoi version v2.75.0, commit abc, built at 2026-01-01T00:00:00Z"],
        "update-alternatives --query editor": ["Name: editor", "Status: manual", "Value: /usr/bin/vim.basic"],
        **fakehost.apt_cache_fresh(),
        **fakehost.deb_installed(*config.effective_shell_basics().all_packages, "nodejs"),
        **fakehost.directory("/usr/local/bin"),
        **fakehost.directory(f"{home}/.local"),
        **fakehost.directory(f"{home}/.local/bin", user="vibe"),
        **fakehost.symlink(f"{home}/.local/bin/bat", "/usr/bin/batcat"),
        **fakehost.symlink(f"{home}/.local/bin/fd", "/usr/bin/fdfind"),
        "p=/root/.ssh/known_hosts;": present(known),
        f"p={home}/.ssh/known_hosts;": present(known),
        "ssh-keygen -F github.com": ["# Host github.com found: line 1", GITHUB_KEY],
        "[ -e /mnt/cryptdata/vibe/.local/share/chezmoi/.git ]": [
            "git=yes",
            f"origin={REPO}",
            f"head={COMMIT}",
            "mods=no",
        ],
        "git config --global --get-all safe.directory": [SOURCE],
        "! -user vibe -print -quit": [],
        "bash -c 'set -o pipefail; C=/usr/local/bin/chezmoi": ["current"],
        "env PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin:/snap/bin nvim --version": [
            "NVIM v0.13.0",
            "Build type: Release",
        ],
        "lazygit --version": ["commit=abc, build date=x, version=0.68.0, os=linux, arch=amd64"],
        "/.cargo/bin/rustup || test -L": ["yes"],
        "component list --installed": ["rust-analyzer-x86_64-unknown-linux-gnu", "rustc-x86_64-unknown-linux-gnu"],
        "npm config get prefix": [f"{home}/.npm-global"],
        "python3 -I -c": [],
        "zellij --version": ["zellij 0.46.1"],
        "p=$(readlink -f /etc/ssh/sshd_config)": present(sshd),
        **fakehost.file("/etc/apt/keyrings/nodesource.gpg", "key"),
        **fakehost.file(
            "/etc/apt/sources.list.d/nodesource.list",
            "deb [signed-by=/etc/apt/keyrings/nodesource.gpg] https://deb.nodesource.com/node_22.x nodistro main\n",
        ),
        **fakehost.file(
            f"{home}/.config/gh/hosts.yml",
            render("gh-hosts.yml.j2", config, github_username="octo", github_token=TOKEN),
            user="vibe",
            mode="-rw-------",
        ),
    }
    for path, mode in (
        ("/mnt", "drwxr-xr-x"),
        ("/mnt/cryptdata", "drwxr-xr-x"),
        (home, "drwxr-x---"),
        (f"{home}/.ssh", "drwx------"),
        (f"{home}/.config", "drwx------"),
        (f"{home}/.config/fish", "drwxr-xr-x"),
        (f"{home}/.config/fish/conf.d", "drwxr-xr-x"),
        (f"{home}/.config/gh", "drwx------"),
        (f"{home}/projects", "drwxr-xr-x"),
        (f"{home}/.npm-global", "drwxr-xr-x"),
        ("/etc/apt/keyrings", "drwxr-xr-x"),
        ("/etc/apt/sources.list.d", "drwxr-xr-x"),
    ):
        owner = "vibe" if path.startswith(home) else "root"
        responses.update(fakehost.stat(path, user=owner, mode=mode))
    for template, path, mode in (
        ("authorized_keys.j2", f"{home}/.ssh/authorized_keys", "-rw-------"),
        ("ssh_rc.j2", f"{home}/.ssh/rc", "-rwx------"),
        ("ssh-agent-forward.fish.j2", f"{home}/.config/fish/conf.d/ssh-agent-forward.fish", "-rw-r--r--"),
        ("npm-paths.fish.j2", f"{home}/.config/fish/conf.d/npm-paths.fish", "-rw-r--r--"),
    ):
        responses.update(fakehost.file(path, render(template, config), user="vibe", mode=mode))
    responses.update(extra)
    return responses


# -- config ---------------------------------------------------------------------


def test_defaults_are_the_roles() -> None:
    config = VibeCodingConfig(ssh_authorized_keys=(KEY,))
    assert (config.user, config.group, str(config.home), config.shell) == ("vibe", "vibe", HOME, "/usr/bin/fish")
    assert config.projects_path == PurePosixPath(f"{HOME}/projects")
    assert config.npm_prefix_path == PurePosixPath(f"{HOME}/.npm-global")
    assert config.npm_tools == (
        "@anthropic-ai/claude-code",
        "@openai/codex",
        "opencode-ai",
        "@mariozechner/pi-coding-agent",
    )
    assert (config.node_major_version, config.neovim_version, config.lazygit_version) == ("22", "0.13.0", "0.68.0")
    assert (config.rustup_version, config.zellij_version) == ("1.29.4", "0.46.1")
    assert config.rustup_checksums == {
        "x86_64": "dd881cd289f588cae10e098b675fe77e2dc66cba7246a2ef2381f33a0f363c13",
        "aarch64": "62688ed6e38d7331725d3d7d6029811188350be85d74f07f6edf22929a8a9125",
    }
    assert config.dotfiles is None


@pytest.mark.parametrize(
    ("overrides", "message"),
    [
        ({"ssh_authorized_keys": ()}, "ssh_authorized_keys must not be empty"),
        ({"install_node": False}, "npm_tools requires install_node"),
        ({"site_path": "/mnt/vibe home"}, "site_path may only use"),
        ({"ssh_authorized_keys": ("ssh-ed25519 AAAA\nssh-rsa BBBB",)}, "string_pattern_mismatch"),
        ({"npm_tools": ("left-pad@1.0.0",)}, "string_pattern_mismatch"),
        ({"projects_dir": "relative"}, "absolute"),
        ({"group": "coders"}, "group must be named like user"),
    ],
)
def test_role_asserts_and_strict_inputs(overrides: dict[str, Any], message: str) -> None:
    fields: dict[str, Any] = {"ssh_authorized_keys": (KEY,), **overrides}
    with pytest.raises(ConfigValidationError, match=message):
        VibeCodingConfig(**fields)


def test_npm_tools_without_node_is_fine_when_empty() -> None:
    assert VibeCodingConfig(ssh_authorized_keys=(KEY,), install_node=False, npm_tools=()).npm_tools == ()


def test_shell_basics_include_overrides_five_fields() -> None:
    base = ShellBasicsConfig(fix_resolv_conf=False, extra_packages=("htop",), manage_fish_config=True)
    effective = VibeCodingConfig(ssh_authorized_keys=(KEY,), shell_basics=base).effective_shell_basics()
    assert (effective.user, effective.user_home, effective.extra_packages) == ("vibe", HOME, ("gh", "zoxide"))
    assert (effective.manage_fish_config, effective.switch_shell, effective.fix_resolv_conf) == (False, True, False)
    bash = VibeCodingConfig(ssh_authorized_keys=(KEY,), shell="/bin/bash").effective_shell_basics()
    assert bash.shell_path == "/bin/bash"


# -- rendering --------------------------------------------------------------------


def test_rendered_files(tmp_path: Path) -> None:
    config = cfg(tmp_path, ssh_authorized_keys=(KEY, "ssh-rsa AAAAB3Nza second"))
    assert render("authorized_keys.j2", config) == (
        f"# Managed by Ansible — vibe_coding_deploy role\n{KEY}\nssh-rsa AAAAB3Nza second\n"
    )
    assert render("ssh_rc.j2", config).endswith(f'    ln -sf "$SSH_AUTH_SOCK" "{HOME}/.ssh/auth_sock"\nfi\n')
    assert render("gh-hosts.yml.j2", config, github_username="octo", github_token=TOKEN) == (
        f'github.com:\n  user: "octo"\n  oauth_token: "{TOKEN}"\n  git_protocol: ssh\n  users:\n    "octo": {{}}\n'
    )
    assert f'set -gx PATH "{HOME}/.npm-global/bin" $PATH' in render("npm-paths.fish.j2", config)


# -- blockinfile and known_hosts ------------------------------------------------------

BLOCK = (
    f"# BEGIN ANSIBLE MANAGED — vibe_coding_deploy\n{sshd_block('vibe')}# END ANSIBLE MANAGED — vibe_coding_deploy\n"
)


def test_blockinfile_appends_replaces_and_is_stable() -> None:
    assert blockinfile(SSHD_BASE, sshd_block("vibe"), SSHD_MARKER) == SSHD_BASE + BLOCK
    # A last line without a newline gets one before the block.
    assert blockinfile("UsePAM yes", sshd_block("vibe"), SSHD_MARKER) == "UsePAM yes\n" + BLOCK
    # An existing block is replaced in place; what follows it stays.
    old = SSHD_BASE + BLOCK.replace("AllowTcpForwarding no", "AllowTcpForwarding yes") + "Subsystem sftp x\n"
    assert blockinfile(old, sshd_block("vibe"), SSHD_MARKER) == SSHD_BASE + BLOCK + "Subsystem sftp x\n"
    converged = SSHD_BASE + BLOCK
    assert blockinfile(converged, sshd_block("vibe"), SSHD_MARKER) == converged
    # Only a BEGIN marker: treated as absent, the block is appended (Ansible's behaviour).
    begin_only = SSHD_BASE + BLOCK.splitlines(True)[0]
    assert blockinfile(begin_only, sshd_block("vibe"), SSHD_MARKER) == begin_only + BLOCK


def test_known_hosts_like_ansible() -> None:
    line = GITHUB_KEY + "\n"
    assert known_hosts(None, "") == line
    assert known_hosts("other ssh-ed25519 AAAA\n", "") == "other ssh-ed25519 AAAA\n" + line
    # The same key: nothing to do.
    assert known_hosts("x\n" + line, f"# Host github.com found: line 2\n{GITHUB_KEY}\n") is None
    # Another ed25519 key for the host: that line is replaced (moved to the end).
    stale = "github.com ssh-ed25519 AAAAstale\n"
    assert known_hosts(
        "a\n" + stale + "b\n", "# Host github.com found: line 2\ngithub.com ssh-ed25519 AAAAstale\n"
    ) == ("a\nb\n" + line)
    # A key of another type only: appended.
    rsa = "github.com ssh-rsa AAAArsa\n"
    assert known_hosts(rsa, "# Host github.com found: line 1\ngithub.com ssh-rsa AAAArsa\n") == rsa + line
    # A hashed entry with the same key: Ansible compares host fields too and
    # adopts a hashed one only for a hashed new key, so it is replaced in clear.
    hashed = "|1|c2FsdA==|aGFzaA== ssh-ed25519 " + GITHUB_KEY.split()[2] + "\n"
    assert known_hosts(hashed, "# Host github.com found: line 1\n" + hashed) == line


# -- host scripts --------------------------------------------------------------------


def state(**overrides: Any) -> scripts.UserState:
    fields: dict[str, Any] = {
        "group_exists": True,
        "group_gid": "1001",
        "user_exists": True,
        "gid": "1001",
        "home": HOME,
        "shell": "/usr/bin/fish",
        "locked": True,
        "password_matches": True,
        "members": (),
    }
    fields.update(overrides)
    return scripts.UserState(**fields)


def test_user_commands_follow_the_user_module() -> None:
    config = VibeCodingConfig(ssh_authorized_keys=(KEY,))
    assert scripts.user_command(config, state()) is None
    assert scripts.user_command(config, scripts.UserState(True, "1001", False)) == (
        "{ [ -d /mnt/cryptdata ] || mkdir -p /mnt/cryptdata; } && "
        "useradd -g vibe -d /mnt/cryptdata/vibe -s /usr/bin/fish -p '!!' -m vibe"
    )
    assert scripts.user_command(config, state(shell="/bin/bash", members=("docker",))) == (
        "usermod -G '' -s /usr/bin/fish vibe"
    )
    assert scripts.user_command(config, state(locked=False, password_matches=False)) == "usermod -p '!!' vibe"
    assert scripts.user_command(config, state(locked=False)) == "usermod -L vibe"
    assert scripts.user_command(config, state(gid="100", home="/home/vibe")) == (
        "usermod -g vibe -d /mnt/cryptdata/vibe vibe"
    )


def test_user_probe_answer_parsing() -> None:
    parsed = scripts.parse_user(
        "group=yes\ngroupgid=1001\nuser=yes\npasswd=vibe:x:1001:1001::/h:/usr/bin/fish\n"
        "locked=yes\npwmatch=no\nmembers=docker,adm\n"
    )
    assert parsed == scripts.UserState(
        True, "1001", True, "1001", "/h", "/usr/bin/fish", True, False, ("docker", "adm")
    )
    with pytest.raises(Exception, match="could not read the user"):
        scripts.parse_user("")


def test_unreadable_file_fails_instead_of_counting_as_absent() -> None:
    assert scripts.read_text("absent") is None
    assert scripts.read_text("present\n" + base64.b64encode(b"x\n").decode()) == "x\n"
    with pytest.raises(Exception, match="could not read a file"):
        scripts.read_text("")


def test_user_commands_switch_like_become() -> None:
    config = VibeCodingConfig(ssh_authorized_keys=(KEY,))
    assert scripts.as_user(config, "true") == "cd / && sudo -H -n -u vibe -- bash -c true"


# -- controller dotfiles ----------------------------------------------------------------


def git(*argv: str, cwd: Path) -> str:
    env = {**os.environ, "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_AUTHOR_NAME": "t", "GIT_COMMITTER_NAME": "t"}
    env |= {"GIT_AUTHOR_EMAIL": "t@example.invalid", "GIT_COMMITTER_EMAIL": "t@example.invalid"}
    return subprocess.run(["git", *argv], cwd=cwd, capture_output=True, text=True, check=True, env=env).stdout


def bare_repo(tmp_path: Path, files: dict[str, str]) -> Path:
    work = tmp_path / "work"
    work.mkdir()
    git("init", "-q", "-b", "trunk", cwd=work)
    for name, content in files.items():
        (work / name).write_text(content)
    git("add", "-A", cwd=work)
    git("commit", "-qm", "init", cwd=work)
    git("tag", "v1", cwd=work)
    bare = tmp_path / "dotfiles.git"
    git("clone", "-q", "--bare", str(work), str(bare), cwd=tmp_path)
    return bare


def test_prepare_dotfiles_bundles_every_ref(tmp_path: Path) -> None:
    bare = bare_repo(tmp_path, {"dot_x": "x\n"})
    out = tmp_path / "out"
    out.mkdir()
    prepared = prepare_dotfiles(f"file://{bare}", out)
    assert prepared.branch == "trunk"
    assert prepared.commit == git("rev-parse", "trunk", cwd=bare).strip()
    clone = tmp_path / "clone"
    git("clone", "-q", "--branch", "trunk", str(prepared.bundle), str(clone), cwd=tmp_path)
    assert git("rev-parse", "HEAD", cwd=clone).strip() == prepared.commit
    assert "v1" in git("tag", cwd=clone)
    with pytest.raises(GitSourceError, match="already holds"):
        prepare_dotfiles(f"file://{bare}", out)


def test_prepare_dotfiles_refuses_submodules_and_credentials(tmp_path: Path) -> None:
    bare = bare_repo(tmp_path, {".gitmodules": '[submodule "x"]\n\tpath = x\n\turl = ../x\n'})
    out = tmp_path / "out"
    out.mkdir()
    with pytest.raises(GitSourceError, match="submodules"):
        prepare_dotfiles(f"file://{bare}", out)
    with pytest.raises(ValueError, match="credentials"):
        prepare_dotfiles("https://user:pw@example.invalid/x.git", tmp_path)  # pragma: allowlist secret


# -- deploys on fake hosts -------------------------------------------------------------------


def test_converged_host_changes_nothing(tmp_path: Path) -> None:
    config = cfg(tmp_path)
    run = run_deploy_fake(deploy_vibe_coding, config, secrets(), responses=converged(config))
    assert run.succeeded, run.error
    assert run.mutating_changed_ops == []
    assert run.executed_commands == []
    assert run.uploads == []
    assert TOKEN not in run.all_text()


def test_fresh_host_plan(tmp_path: Path) -> None:
    config = cfg(tmp_path)
    run = run_deploy_fake(
        deploy_vibe_coding,
        config,
        secrets(),
        responses={**LINUX, "uname -m": ["aarch64"], "u=vibe; g=vibe": ["group=no", "user=no"]}
        | {"p=/root/.ssh/known_hosts;": ["absent"], f"p={HOME}/.ssh/known_hosts;": ["absent"]}
        | {"p=$(readlink -f /etc/ssh/sshd_config)": present(SSHD_BASE), "command -v apt-get": ["/usr/bin/apt-get"]}
        | {"tasks/coding_tools.yml": ["install @anthropic-ai/claude-code"]},
    )
    assert run.succeeded, run.error
    changed = run.mutating_changed_ops
    order = [
        "Vibe coding | Ensure group vibe",
        "Vibe coding | Ensure user vibe",
        f"Vibe coding | Write {HOME}/.ssh/authorized_keys",
        "Vibe coding | Shell basics | Install shell basics packages",
        "Vibe coding | Shell basics | Switch login shell of vibe to /usr/bin/fish",
        "Vibe coding | Trust GitHub's SSH host key in /root/.ssh/known_hosts",
        f"Vibe coding | Clone {REPO} into {SOURCE}",
        "Vibe coding | Initialize chezmoi and apply the dotfiles",
        f"Vibe coding | Write {HOME}/.config/gh/hosts.yml",
        "Vibe coding | Install Node.js",
        "Vibe coding | Install Neovim 0.13.0 into /opt",
        "Vibe coding | Install lazygit 0.68.0",
        "Vibe coding | Install rustup 1.29.4 for vibe",
        "Vibe coding | Ensure rust-analyzer is installed",
        "Vibe coding | Install or update npm tools (system-wide copies removed)",
        "Vibe coding | Install zellij 0.46.1",
        "Vibe coding | Install /etc/ssh/sshd_config after sshd -t and reload ssh",
    ]
    assert [name for name in changed if name in order] == order
    # arm64 assets, as the role's arch maps pick them.
    commands = "\n".join(run.executed_commands)
    assert "nvim-linux-arm64.tar.gz" in commands
    assert "lazygit_0.68.0_linux_arm64.tar.gz" in commands
    assert "zellij-aarch64-unknown-linux-musl.tar.gz" in commands
    assert "aarch64-unknown-linux-gnu/rustup-init" in commands
    assert TOKEN not in run.all_text()
    assert [path for path, _ in run.secret_files] == [f"{HOME}/.config/gh/hosts.yml"]
    assert run.upload("/etc/ssh/.sshd_config.ops-deploy-vibe-coding") == (SSHD_BASE + BLOCK).encode()


def test_drift_is_repaired_step_by_step(tmp_path: Path) -> None:
    config = cfg(tmp_path)
    run = run_deploy_fake(
        deploy_vibe_coding,
        config,
        secrets(),
        responses=converged(
            config,
            **{
                "[ -e /mnt/cryptdata/vibe/.local/share/chezmoi/.git ]": [
                    "git=yes",
                    f"origin={REPO}",
                    f"head={'2' * 40}",
                    "mods=no",
                ],
                "-maxdepth 1 -type f -name": ["id_ed25519", "id_rsa"],
                **fakehost.file(f"{HOME}/.ssh/id_ed25519", "k", user="vibe", mode="-rw-------"),
                **fakehost.file(f"{HOME}/.ssh/id_rsa", "k", user="vibe", mode="-rw-------"),
                "p=$(readlink -f /etc/ssh/sshd_config)": present(SSHD_BASE),
            },
        ),
    )
    assert run.succeeded, run.error
    assert run.mutating_changed_ops == [
        "Vibe coding | Remove SSH private key id_ed25519",
        "Vibe coding | Remove SSH private key id_rsa",
        "Vibe coding | Ensure /var/lib/ops-deploy/vibe-coding",
        "Vibe coding | Upload the dotfiles bundle",
        f"Vibe coding | Update {SOURCE} to 111111111111",
        "Vibe coding | Initialize chezmoi and apply the dotfiles",
        "Vibe coding | Stage the sshd_config with the vibe Match block",
        "Vibe coding | Install /etc/ssh/sshd_config after sshd -t and reload ssh",
    ]


def test_local_modifications_refuse_before_any_change(tmp_path: Path) -> None:
    config = cfg(tmp_path)
    responses = converged(
        config,
        **{
            "[ -e /mnt/cryptdata/vibe/.local/share/chezmoi/.git ]": [
                "git=yes",
                f"origin={REPO}",
                f"head={COMMIT}",
                "mods=yes",
            ]
        },
    )
    run = run_deploy_fake(deploy_vibe_coding, config, secrets(), responses=responses)
    assert "Local modifications exist in the destination" in str(run.error)
    assert run.executed_commands == []


def test_github_login_follows_the_token(tmp_path: Path) -> None:
    config = cfg(tmp_path)
    off = run_deploy_fake(
        deploy_vibe_coding,
        config,
        secrets(username="", token=""),
        responses=converged(config),
    )
    assert off.mutating_changed_ops == [
        f"Vibe coding | Remove {HOME}/.config/gh/hosts.yml (GitHub CLI login not managed)"
    ]
    refused = run_deploy_fake(deploy_vibe_coding, config, secrets(username=""), responses=converged(config))
    assert "needs github_username" in str(refused.error)
    assert refused.executed_commands == []
    without = run_deploy_fake(deploy_vibe_coding, config, None, responses=converged(config))
    assert without.mutating_changed_ops == off.mutating_changed_ops


def test_optional_parts_can_be_left_out(tmp_path: Path) -> None:
    config = cfg(
        tmp_path,
        dotfiles=None,
        install_node=False,
        npm_tools=(),
        install_rust=False,
        zellij_install=False,
        sshd_hardening=False,
    )
    run = run_deploy_fake(
        deploy_vibe_coding,
        config,
        secrets(),
        responses=converged(config, **{"zellij --version": [], "p=$(readlink -f /etc/ssh/sshd_config)": ["absent"]}),
    )
    assert run.succeeded, run.error
    assert run.mutating_changed_ops == []
    facts = "\n".join(run.fact_commands)
    assert "chezmoi" not in facts.replace("/usr/local/bin/chezmoi --version", "")
    assert "zellij --version" not in facts


def test_unsupported_architecture_fails_planning(tmp_path: Path) -> None:
    config = cfg(tmp_path)
    run = run_deploy_fake(
        deploy_vibe_coding, config, secrets(), responses=converged(config, **{"uname -m": ["riscv64"]})
    )
    assert "Unsupported architecture for Neovim release tarball: riscv64" in str(run.error)
    assert run.executed_commands == []


def test_unreadable_checkout_is_decided_after_the_ownership_repair(tmp_path: Path) -> None:
    config = cfg(tmp_path)
    run = run_deploy_fake(
        deploy_vibe_coding,
        config,
        secrets(),
        responses=converged(
            config,
            **{
                "[ -e /mnt/cryptdata/vibe/.local/share/chezmoi/.git ]": ["git=no"],
                "! -user vibe -print -quit": [SOURCE],
                **fakehost.directory(f"{HOME}/.local/share"),
            },
        ),
    )
    assert run.succeeded, run.error
    assert run.mutating_changed_ops[:5] == [
        f"Vibe coding | Set ownership of {SOURCE}",
        f"Vibe coding | Give {HOME}/.local/share to vibe",
        "Vibe coding | Ensure /var/lib/ops-deploy/vibe-coding",
        "Vibe coding | Upload the dotfiles bundle",
        f"Vibe coding | Clone or update {SOURCE} to 111111111111",
    ]
    with pytest.raises(ValueError, match="mode must be"):
        scripts.checkout_command(config, PurePosixPath(SOURCE), "/b", dotfiles(tmp_path), mode="other")


def test_chezmoi_step_and_probe_leave_externals_out() -> None:
    source = PurePosixPath(SOURCE)
    assert '"$C" status --exclude=externals --source' in scripts.chezmoi_probe(source)
    apply = scripts.chezmoi_apply(source)
    assert '"$C" status --exclude=externals --source' in apply
    assert '"$C" apply --force --exclude=externals --source' in apply


@pytest.mark.skipif(not shutil.which("chezmoi") or not shutil.which("bash"), reason="needs chezmoi and bash")
def test_chezmoi_step_converges_with_an_unreachable_external(tmp_path: Path) -> None:
    # A git-repo external the user cannot fetch (no key, no agent during a deploy).
    home, src = tmp_path / "home", tmp_path / "src"
    home.mkdir()
    src.mkdir()
    (src / "dot_foo").write_text("hi\n")
    (src / ".chezmoiexternal.toml").write_text(
        '["projects/agent-stuff"]\n    type = "git-repo"\n    url = "git@github.invalid:ephes/nope.git"\n'
    )
    env = {k: v for k, v in os.environ.items() if not k.startswith(("XDG_", "CHEZMOI_"))}
    env.update(HOME=str(home), GIT_SSH_COMMAND="false")
    chezmoi = shutil.which("chezmoi") or "chezmoi"

    def run(script: str) -> subprocess.CompletedProcess[str]:
        script = script.replace(scripts.CHEZMOI, chezmoi)
        return subprocess.run(["bash", "-c", script], env=env, capture_output=True, text=True, check=False)

    assert run(scripts.chezmoi_probe(PurePosixPath(src))).stdout.strip() == "pending"
    applied = run(scripts.chezmoi_apply(PurePosixPath(src)))
    assert applied.returncode == 0, applied.stderr
    assert (home / ".foo").read_text() == "hi\n"
    assert not (home / "projects").exists()
    assert run(scripts.chezmoi_probe(PurePosixPath(src))).stdout.strip() == "current"


@pytest.mark.parametrize("installed", [["zellij 0.43.1"], ["zellij 0.46.10"], []])
def test_zellij_other_or_missing_version_is_replaced(tmp_path: Path, installed: list[str]) -> None:
    config = cfg(tmp_path)
    run = run_deploy_fake(
        deploy_vibe_coding, config, secrets(), responses=converged(config, **{"zellij --version": installed})
    )
    assert run.succeeded, run.error
    assert run.mutating_changed_ops == ["Vibe coding | Install zellij 0.46.1"]


def test_zellij_at_the_pinned_version_is_left_alone(tmp_path: Path) -> None:
    config = cfg(tmp_path)
    run = run_deploy_fake(deploy_vibe_coding, config, secrets(), responses=converged(config))
    assert run.succeeded, run.error
    assert "Vibe coding | Install zellij 0.46.1" not in run.mutating_changed_ops


def test_agent_forwarding_off_closes_sshd_and_uses_gh_for_git(tmp_path: Path) -> None:
    from ops_deploy.services.vibe_coding.render import GIT_HTTPS_CONFIG

    assert "AllowAgentForwarding no\n" in sshd_block("vibe", agent_forwarding=False)
    assert "helper = !gh auth git-credential" in GIT_HTTPS_CONFIG
    config = cfg(tmp_path, agent_forwarding=False)
    git_state = "runuser -u vibe -- /bin/sh -c 'f=/mnt/cryptdata/vibe/.config/git/config; if [ -L"
    run = run_deploy_fake(deploy_vibe_coding, config, secrets(), responses=converged(config, **{git_state: ["absent"]}))
    assert run.succeeded, run.error
    assert not run.fish_unsafe_commands
    changed = run.mutating_changed_ops
    assert f"Vibe coding | Write {HOME}/.config/git/config (git over HTTPS with the GitHub CLI login)" in changed
    assert changed[-2:] == [
        "Vibe coding | Stage the sshd_config with the vibe Match block",
        "Vibe coding | Install /etc/ssh/sshd_config after sshd -t and reload ssh",
    ]
    staged = run.upload("/etc/ssh/.sshd_config.ops-deploy-vibe-coding").decode()
    assert staged == blockinfile(SSHD_BASE, sshd_block("vibe", agent_forwarding=False), SSHD_MARKER)
    commands = run.executed_commands
    install = next(c for c in commands if "sshd -t -f" in c)
    assert "sshd -T -C user=vibe,host=localhost,addr=127.0.0.1" in install
    assert "grep -viqxE" in install
    assert "include" in install
    # The git config is written by the account itself, and only if it is still ours or absent.
    write = next(c for c in commands if "base64 -d" in c and ".config/git/config" in c)
    assert "runuser -u vibe --" in write
    assert "not managed by this deploy" in write
    assert TOKEN not in run.all_text()
    # Without a managed GitHub CLI login there is no token to use: no git config.
    off = run_deploy_fake(deploy_vibe_coding, config, secrets(username="", token=""), responses=converged(config))
    assert not any(".config/git/config" in name for name in off.mutating_changed_ops)


def test_agent_forwarding_off_keeps_a_foreign_git_config_and_checks_an_unchanged_sshd(tmp_path: Path) -> None:
    config = cfg(tmp_path, agent_forwarding=False)
    git_state = "runuser -u vibe -- /bin/sh -c 'f=/mnt/cryptdata/vibe/.config/git/config; if [ -L"
    closed = blockinfile(SSHD_BASE, sshd_block("vibe", agent_forwarding=False), SSHD_MARKER)
    for state in ("foreign", "link"):
        refused = run_deploy_fake(
            deploy_vibe_coding, config, secrets(), responses=converged(config, **{git_state: [state]})
        )
        assert "merge its GitHub HTTPS entries by hand" in str(refused.error)
    base = {git_state: ["current"], "p=$(readlink -f /etc/ssh/sshd_config)": present(closed)}
    allowed = run_deploy_fake(
        deploy_vibe_coding,
        config,
        secrets(),
        responses=converged(config, **base, **{"sshd -T -C user=vibe": ["allowed"]}),
    )
    assert "still allows agent forwarding" in str(allowed.error)
    refused = run_deploy_fake(
        deploy_vibe_coding,
        config,
        secrets(),
        responses=converged(config, **base, **{"sshd -T -C user=vibe": ["refused"]}),
    )
    assert refused.succeeded, refused.error
    assert not any("sshd" in name or ".config/git" in name for name in refused.mutating_changed_ops)


def test_git_https_scripts_behave_as_planned(tmp_path: Path) -> None:
    from ops_deploy.services.vibe_coding import host_scripts as hs
    from ops_deploy.services.vibe_coding.render import GIT_HTTPS_CONFIG, GIT_HTTPS_MARKER

    target = tmp_path / "git" / "config"

    def sh(command: str) -> subprocess.CompletedProcess[str]:
        # Drop the runuser prefix: run the same /bin/sh script as the test user.
        script = shlex.split(command)[-1]
        return subprocess.run(["/bin/sh", "-c", script], capture_output=True, text=True)

    def state() -> str:
        return sh(hs.git_https_state_command("u", str(target), GIT_HTTPS_CONFIG, GIT_HTTPS_MARKER)).stdout.strip()

    write = hs.git_https_write_command("u", str(target), GIT_HTTPS_CONFIG, GIT_HTTPS_MARKER)
    assert state() == "absent"
    assert sh(write).returncode == 0
    assert target.read_text() == GIT_HTTPS_CONFIG
    assert state() == "current"
    target.write_text(GIT_HTTPS_MARKER + "[old]\n")
    assert state() == "ours"
    target.write_text("[alias]\n\tst = status\n")
    assert state() == "foreign"
    assert sh(write).returncode == 1
    assert target.read_text() == "[alias]\n\tst = status\n"
    target.unlink()
    os.mkfifo(target)
    assert state() == "foreign"
    assert sh(write).returncode == 1
    target.unlink()
    target.symlink_to(tmp_path / "elsewhere")
    assert state() == "link"
    assert sh(write).returncode == 1
    assert not (tmp_path / "elsewhere").exists()


@pytest.mark.parametrize(
    ("main", "dropin", "ok"),
    [
        ("Include /etc/ssh/sshd_config.d/*.conf\nMatch User vibe\n  AllowAgentForwarding no\n", "", True),
        ("include /etc/ssh/sshd_config.d/*.conf\n", "", True),
        ("Include /etc/ssh/other/*.conf\n", "", False),
        ("Include /etc/ssh/sshd_config.d/*.conf\n", "Include /tmp/x.conf\n", False),
        ("Match Address 10.0.0.0/8\n  AllowAgentForwarding yes\n", "", False),
        ("", "Match LocalPort 2222\n  allowagentforwarding YES\n", False),
        ("Match Address 10.0.0.0/8\n  AllowAgentForwarding=yes\n", "", False),
        ('Match Address 10.0.0.0/8\n  AllowAgentForwarding "yes"\n', "", False),
        ("Include=/etc/ssh/other.conf\n", "", False),
        ('Include "/etc/ssh/other.conf"\n', "", False),
        ("Match User vibe\n  AllowAgentForwarding=no\n", 'Match User x\n  AllowAgentForwarding "no"\n', True),
        ("", "SYMLINK", False),
        ('Match Address 10.0.0.0/8\n  "AllowAgentForwarding" yes\n', "", False),
        ('"Include" /etc/ssh/other.conf\n', "", False),
        ("Include /etc/ssh/sshd_config.d/*.conf # Debian\n", "AllowAgentForwarding no # scanner\n", True),
        ("MISSING", "", False),
    ],
)
def test_forwarding_check_fails_closed_on_includes_and_other_grants(
    tmp_path: Path, main: str, dropin: str, ok: bool
) -> None:
    from ops_deploy.services.vibe_coding.host_scripts import no_forwarding_check

    config, dropins = tmp_path / "sshd_config", tmp_path / "d"
    dropins.mkdir()
    if main != "MISSING":
        config.write_text(main)  # a missing file is a read error: the check fails
    if (
        dropin == "SYMLINK"
        and "GNU grep" not in subprocess.run(["grep", "--version"], capture_output=True, text=True).stdout
    ):
        pytest.skip("following symlinked drop-ins with grep -R is GNU grep behaviour (the Debian target)")
    if dropin == "SYMLINK":
        (tmp_path / "elsewhere.conf").write_text("AllowAgentForwarding yes\n")
        (dropins / "x.conf").symlink_to(tmp_path / "elsewhere.conf")
    else:
        (dropins / "x.conf").write_text(dropin)
    command = no_forwarding_check("vibe", str(config)).replace("/etc/ssh/sshd_config.d", str(dropins))
    # sshd itself is out of scope here: the effective-setting clause is replaced by "true".
    command = "true" + command[command.index(" && ") :]
    assert "/etc/ssh/sshd_config.d " not in command
    assert (subprocess.run(["/bin/sh", "-c", command]).returncode == 0) is ok


def test_no_forwarding_needs_the_sshd_block() -> None:
    with pytest.raises(ValueError, match="agent_forwarding=False needs sshd_hardening"):
        VibeCodingConfig(ssh_authorized_keys=(KEY,), agent_forwarding=False, sshd_hardening=False)
