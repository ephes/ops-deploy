"""Deploy-level scenarios for graphyard core against the fake connector."""

import hashlib
import json
from pathlib import Path
from typing import Any

import pytest

from ops_deploy.core import ConfigValidationError
from ops_deploy.core.secrets import SecretValues
from ops_deploy.services.graphyard import GraphyardConfig, MetricSpecs, deploy_graphyard_core
from ops_deploy.services.graphyard import core as core_module
from ops_deploy.testing import FakeRun, RecordingRsyncRunner, run_deploy_fake
from tests import fakehost
from tests.graphyard_fixtures import (
    REF,
    SECRETS,
    SPECS,
    core_config,
    macmini_core_config,
    make_source,
    secrets_values,
)
from tests.test_infra_docker_vector import DOCKER_PACKAGES, docker_converged

# ensure_python's lookup: uv finds the pinned release in the service user's store.
PYTHON_FIND = "uv python find --managed-python --system --no-python-downloads --no-cache 3.15.3"
PREFIX = "Deploy graphyard core | "
SITE = "/opt/apps/graphyard/site"
DB = f"{SITE}/src/django/db.sqlite3"
ENV = "/etc/graphyard/graphyard.env"
COMPOSE = "/opt/apps/graphyard/docker-compose.yml"
SPECS_FILE = "/etc/graphyard/metric-collection-specs.json"
RELEASES = "/etc/graphyard/inventory-releases.json"
UNITS = "/etc/systemd/system"
READ_ONLY = {
    "Check Docker and Compose",
    "Require the Grafana provisioning assets",
    "Wait for the InfluxDB API",
    "Verify Grafana InfluxDB v1 auth",
    "Require Docker Compose 2.24 or later",
    "Require pyproject.toml in the site",
    "Require uv.lock in the site",
    "Require the InfluxDB container to be running",
    "Validate the release registry without fetching or changing the database",
    "Wait for the graphyard web port",
    "Query the Graphyard health endpoint",
    "Verify graphyard services are active",
    "Check graphyard-agent runs the Python agent",
}


@pytest.fixture
def source(tmp_path: Path) -> Path:
    return make_source(tmp_path)


@pytest.fixture
def cfg(source: Path) -> GraphyardConfig:
    return macmini_core_config(source)


def digest(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def as_file(
    path: str, text: str, *, user: str = "root", group: str = "root", mode: str = "-rw-r--r--"
) -> dict[str, Any]:
    return {**fakehost.file(path, text), **fakehost.stat(path, user=user, group=group, mode=mode)}


def specs_probe(rendered: str) -> list[str]:
    """What the specs probe prints for a database holding exactly ``rendered``'s specs (written independently)."""

    lines = []
    for spec in json.loads(rendered)["metric_collection_specs"]:
        state = [spec.get("enabled", True), spec["spec_type"], spec.get("interval_seconds", 60), spec.get("config", {})]
        lines.append(f"spec {digest(spec['name'])} {digest(json.dumps(state, sort_keys=True))}")
    return lines


def converged(cfg: GraphyardConfig, secrets: SecretValues | None = None, /, **drift: str) -> dict[str, Any]:
    """Facts of a host where graphyard core is fully deployed; ``drift`` overrides file content by path."""

    secrets = secrets or secrets_values()
    render = core_module.render
    files = {
        ENV: (render("graphyard.env.j2", cfg, secrets), "graphyard", "-rw-r-----"),
        COMPOSE: (render("docker-compose.yml.j2", cfg, secrets), "root", "-rw-r-----"),
        f"{UNITS}/graphyard-runtime.service": (render("graphyard-runtime.service.j2", cfg, secrets), "root", None),
        f"{UNITS}/graphyard-web.service": (render("graphyard-web.service.j2", cfg, secrets), "root", None),
        f"{UNITS}/graphyard-agent.service": (render("graphyard-agent.service.j2", cfg, secrets), "root", None),
    }
    if cfg.metric_specs is not None:
        files[SPECS_FILE] = (core_module.render_specs(cfg, secrets), "graphyard", "-rw-r-----")
    if cfg.inventory_release_sources is not None:
        files[RELEASES] = (core_module.render_releases(cfg.inventory_release_sources), "graphyard", "-rw-r-----")
        for kind in ("service", "timer"):
            text = render(f"inventory-releases.{kind}.j2", cfg, secrets)
            files[f"{UNITS}/graphyard-inventory-releases.{kind}"] = (text, "root", None)
    responses: dict[str, Any] = {
        # Probes first: the fake connector answers with the first key a command contains.
        "metric_collection_spec": [],
        "--dry-run 2>&1": ["current"],
        "collectstatic --noinput --dry-run": ["current"],
        "migrate --check --plan": ["current"],
        **docker_converged(),
        **fakehost.accounts({"graphyard": "/opt/apps/graphyard"}, ("docker",), shell="/bin/bash"),
        **fakehost.deb_installed(*DOCKER_PACKAGES, "rsync"),
        **fakehost.directory("/opt/apps/graphyard", user="graphyard"),
        **fakehost.directory(SITE, user="graphyard"),
        **fakehost.stat("/etc/graphyard", group="graphyard", mode="drwxr-x---"),
        **fakehost.directory("/var/lib/graphyard"),
        **fakehost.directory("/var/lib/graphyard/influxdb2", user="1000"),
        **fakehost.directory("/var/lib/graphyard/influxdb2-config", user="1000"),
        **fakehost.directory("/var/lib/graphyard/grafana", user="472"),
        **fakehost.directory(UNITS),
        "stat -c '%u %g %a' /var/lib/graphyard/influxdb2-config": ["1000 0 775"],
        "stat -c '%u %g %a' /var/lib/graphyard/influxdb2": ["1000 0 755"],
        "stat -c '%u %g %a' /var/lib/graphyard/grafana": ["472 472 755"],
        "docker network inspect graphyard-monitoring": ["present"],
        "influx v1 auth list": ["present"],
        "graphyard-grafana check": ["ok"],
        "influx bucket list": ["0123abcd 15552000"],
        f"test -e {SITE}/.venv/bin/python": ["present"],
        f"test -e {DB}": ["present"],
        f"stat -c '%U:%G %a' {DB}": ["graphyard:graphyard 640"],
        "/usr/local/bin/uv --version": ["uv 0.13.4 (x86_64-unknown-linux-gnu)"],
        **fakehost.file("/usr/local/bin/uvx", "uvx"),
        **fakehost.directory("/usr/local/bin"),
    }
    for container, service in (("graphyard-influxdb", "influxdb"), ("graphyard-grafana", "grafana")):
        responses[f"{{{{ end }}}} @exists' {container}"] = [f"graphyard-runtime|{service} @exists"]
    if cfg.metric_specs is not None:
        responses["metric_collection_spec"] = specs_probe(core_module.render_specs(cfg, secrets))
    else:
        del responses["metric_collection_spec"]
    for unit in ("graphyard-runtime", "graphyard-web", "graphyard-agent"):
        responses.update(fakehost.service(f"{unit}.service"))
    responses.update(fakehost.service("graphyard-inventory-releases.timer"))
    for path, (text, group, mode) in files.items():
        responses.update(as_file(path, drift.get(path, text), group=group, mode=mode or "-rw-r--r--"))
    responses[PYTHON_FIND] = ["present"]
    return responses


def deploy(
    cfg: GraphyardConfig,
    responses: dict[str, Any] | None = None,
    secrets: SecretValues | None = None,
    rsync: RecordingRsyncRunner | None = None,
) -> FakeRun:
    run = run_deploy_fake(
        deploy_graphyard_core,
        cfg,
        secrets or secrets_values(),
        rsync or RecordingRsyncRunner(),
        responses=responses if responses is not None else fakehost.UBUNTU,
    )
    assert run.succeeded, (run.error, [op.name for op in run.ops if not op.succeeded])
    return run


AFTER_SITE_CHANGE = [
    "Sync runtime dependencies with uv",
    "Run Django migrations",
    "Collect static files",
    "Apply declarative metric collection specs",
    "Restart graphyard-web.service",
    "Restart graphyard-agent.service",
]


def mutating(run: FakeRun) -> list[str]:
    return [name.removeprefix(PREFIX) for name in run.mutating_changed_ops]


def assert_no_secret_leaks(run: FakeRun) -> None:
    text = run.all_text()
    for key, value in SECRETS.items():
        assert value not in text, f"{key} leaked"


def test_second_run_changes_nothing(cfg: GraphyardConfig) -> None:
    rsync = RecordingRsyncRunner()
    run = deploy(cfg, converged(cfg), rsync=rsync)

    assert mutating(run) == []
    assert {name.removeprefix(PREFIX) for name in run.changed_ops} <= READ_ONLY
    assert run.uploaded_paths == []
    assert [call for call in rsync.calls if "--dry-run" not in call] == []
    # Only the read-only checks of Grafana's InfluxDB login and of its Flux read
    # token read a secret (on stdin).
    flux = [stdin for command, stdin in run.stdin if "graphyard-grafana check" in command]
    assert flux == [f"{SECRETS['influx_token']}\n"]
    others = [command for command, _ in run.stdin if "graphyard-grafana check" not in command]
    assert [command.rsplit(" ", 1)[1] for command in others] == ["check"]
    assert_no_secret_leaks(run)


def test_first_run_installs_everything(cfg: GraphyardConfig) -> None:
    rsync = RecordingRsyncRunner(responses={"--dry-run": [">f+++++++++ pyproject.toml"]})
    run = deploy(cfg, rsync=rsync)
    commands = run.executed_commands
    ops = mutating(run)

    assert "groupadd -r graphyard" in commands
    assert any(c.startswith("useradd -d /opt/apps/graphyard -s /bin/bash -g graphyard") for c in commands)
    real = [call for call in rsync.calls if "--dry-run" not in call]
    assert len(real) == 1
    assert real[0][-1].endswith(f":{SITE}/")
    assert "--delete" in real[0]
    assert "--chown=graphyard:graphyard" in real[0]
    assert {f"--exclude={pattern}" for pattern in core_module.SOURCE_EXCLUDES} <= set(real[0])
    assert any("install docker-ce" in c for c in commands)
    assert "chown 1000:0 /var/lib/graphyard/influxdb2 && chmod 0755 /var/lib/graphyard/influxdb2" in commands
    assert (
        "chown 1000:0 /var/lib/graphyard/influxdb2-config && chmod 0775 /var/lib/graphyard/influxdb2-config" in commands
    )
    assert "chown 472:472 /var/lib/graphyard/grafana && chmod 0755 /var/lib/graphyard/grafana" in commands
    assert "docker network create graphyard-monitoring" in commands
    assert "systemctl start graphyard-runtime.service" in commands
    # Started by this run: no restart (and no container recreation) on top.
    assert "systemctl restart graphyard-runtime.service" not in commands
    assert "Create Grafana InfluxDB v1 auth when missing" in ops
    assert any("uv venv --python 3.15.3 /opt/apps/graphyard/site/.venv" in c for c in commands)
    assert any("uv sync --no-default-groups --no-dev" in c for c in commands)
    assert any("manage.py migrate --noinput" in c for c in commands)
    assert any("manage.py collectstatic --noinput" in c for c in commands)
    assert any(
        "apply_metric_collection_specs --file /etc/graphyard/metric-collection-specs.json --prune" in c
        for c in commands
    )
    assert any("influx bucket update --id" in c and "--retention 180d" in c for c in commands)
    assert run.upload(RELEASES).decode() == core_module.render_releases(cfg.inventory_release_sources or ())
    assert run.upload(f"{UNITS}/graphyard-web.service").decode() == core_module.render(
        "graphyard-web.service.j2", cfg, secrets_values()
    )
    assert "systemctl start graphyard-inventory-releases.timer" in commands
    assert "systemctl start graphyard-web.service" in commands
    assert "systemctl start graphyard-agent.service" in commands
    assert "systemctl restart graphyard-web.service" not in commands
    # Secret files are installed from stdin, never uploaded or put on a command line.
    assert ENV not in run.uploaded_paths
    assert COMPOSE not in run.uploaded_paths
    assert SPECS_FILE not in run.uploaded_paths
    installed = [command for command, _ in run.stdin if "python3 -I -c" in command]
    assert any(ENV.rsplit("/", 1)[1] in command for command in installed)
    assert_no_secret_leaks(run)


def test_compose_change_restarts_the_runtime_only(cfg: GraphyardConfig) -> None:
    run = deploy(cfg, converged(cfg, **{COMPOSE: "services: {}\n"}))

    assert mutating(run) == ["Render Graphyard compose file", "Restart graphyard-runtime.service"]
    assert_no_secret_leaks(run)


def test_runtime_unit_change_reloads_and_restarts(cfg: GraphyardConfig) -> None:
    run = deploy(cfg, converged(cfg, **{f"{UNITS}/graphyard-runtime.service": "[Unit]\n"}))

    assert mutating(run) == [
        "Install systemd unit graphyard-runtime.service",
        "Reload systemd for graphyard-runtime.service",
        "Restart graphyard-runtime.service",
    ]


def test_unmanaged_container_is_removed_and_the_runtime_restarted(cfg: GraphyardConfig) -> None:
    responses = converged(cfg)
    responses["{{ end }} @exists' graphyard-grafana"] = [" @exists"]

    run = deploy(cfg, responses)

    assert mutating(run) == [
        "Remove unmanaged container graphyard-grafana before the Compose takeover",
        "Restart graphyard-runtime.service",
    ]
    assert "docker rm -f graphyard-grafana" in run.executed_commands
    commands = run.executed_commands
    version_check = next(i for i, c in enumerate(commands) if "Docker Compose 2.24.0" in c)
    removal = commands.index("docker rm -f graphyard-grafana")
    assert version_check < removal, "the Compose version is checked before the takeover"


def test_unmanaged_containers_stay_when_the_migration_is_off(source: Path) -> None:
    cfg = macmini_core_config(source, runtime={"migrate_unmanaged_containers": False})
    responses = converged(cfg)
    responses["{{ end }} @exists' graphyard-grafana"] = ["other|grafana @exists"]

    assert mutating(deploy(cfg, responses)) == []


def test_source_change_syncs_installs_migrates_and_restarts_the_app(cfg: GraphyardConfig) -> None:
    rsync = RecordingRsyncRunner(responses={"--dry-run": [">f.st...... src/graphyard/views.py"]})
    run = deploy(cfg, converged(cfg), rsync=rsync)

    assert mutating(run) == [
        "Sync Graphyard source",
        "Sync runtime dependencies with uv",
        "Run Django migrations",
        "Collect static files",
        "Apply declarative metric collection specs",
        "Restart graphyard-web.service",
        "Restart graphyard-agent.service",
    ]
    assert "systemctl restart graphyard-runtime.service" not in run.executed_commands


def test_dependencies_are_checked_and_synced_for_the_pinned_python(cfg: GraphyardConfig) -> None:
    """A venv of another Python makes the dry run report work; ``uv sync --python`` replaces it."""

    responses = converged(cfg)
    responses["--dry-run 2>&1"] = ["pending"]
    run = deploy(cfg, responses)

    assert mutating(run) == AFTER_SITE_CHANGE
    (check,) = [command for command in run.fact_commands if "uv sync" in command and "--dry-run" in command]
    assert f"--no-default-groups --no-dev --python {cfg.python_version} --dry-run" in check
    # uv prints "Would make no changes" also when it would only replace the venv.
    assert "! printf '%s\\n' \"$out\" | grep -q '^Would replace project environment'" in check
    # The step dry-runs the source it is about to install before uv replaces the venv.
    (guard, sync) = [command for command in run.executed_commands if " sync " in command]
    assert guard.endswith(f"uv sync --no-default-groups --no-dev --python {cfg.python_version} --dry-run")
    assert sync.endswith(f"uv sync --no-default-groups --no-dev --python {cfg.python_version}")
    assert not any("uv venv" in command for command in run.executed_commands)


def test_wrong_owners_are_fixed_but_logyards_files_are_left_alone(cfg: GraphyardConfig) -> None:
    """The shared Grafana tree: Graphyard owns it except Logyard's datasource file and dashboards."""

    responses = converged(cfg)
    responses[f"find {SITE} "] = [f"{SITE}/deploy/grafana/provisioning/dashboards-json"]

    run = deploy(cfg, responses)

    assert mutating(run) == ["Ensure ownership for synced files", *AFTER_SITE_CHANGE]
    chown = next(c for c in run.executed_commands if c.startswith(f"find {SITE} "))
    assert (
        f"\\( -path {SITE}/deploy/grafana/provisioning/datasources/logyard.yaml "
        f"-o -path {SITE}/deploy/grafana/dashboards/logyard \\) -prune -o" in chown
    )
    assert chown.endswith("-exec chown -h graphyard:graphyard {} +")
    probe = next(c for c in run.fact_commands if c.startswith(f"find {SITE} "))
    assert "-prune -o" in probe


def test_dashboards_mount_point_is_never_deleted_by_the_sync(cfg: GraphyardConfig) -> None:
    rsync = RecordingRsyncRunner(responses={"--dry-run": [">f.st...... README.md"]})
    deploy(cfg, converged(cfg), rsync=rsync)

    real = next(call for call in rsync.calls if "--dry-run" not in call)
    assert "--exclude=deploy/grafana/provisioning/dashboards-json/" in real


def test_env_change_rewrites_it_migrates_and_restarts_web_and_agent(source: Path) -> None:
    cfg = macmini_core_config(source)
    new = macmini_core_config(source, django={"allowed_hosts": ("127.0.0.1", "new.example.invalid")})

    run = deploy(new, converged(cfg))

    # New settings may need migrations or static files the old ones did not (the role runs both always).
    assert mutating(run) == [
        "Render Graphyard environment file",
        "Run Django migrations",
        "Collect static files",
        "Apply declarative metric collection specs",
        "Restart graphyard-web.service",
        "Restart graphyard-agent.service",
    ]


def test_a_stale_django_env_is_removed_without_a_restart(cfg: GraphyardConfig) -> None:
    # The 2026-03 .env (0644, secrets, unused HOME_ASSISTANT_*); the env file in /etc/graphyard is the source.
    responses = converged(cfg)
    responses.update(fakehost.stat(f"{SITE}/src/django/.env", user="graphyard", mode="-rw-r--r--"))

    run = deploy(cfg, responses)

    assert mutating(run) == ["Remove the stale Django .env"]
    assert f"rm -f {SITE}/src/django/.env" in run.executed_commands
    assert mutating(deploy(cfg, converged(cfg))) == []


def test_bound_ingest_tokens_switch_appends_the_line_and_restarts_web_and_agent(source: Path) -> None:
    cfg = macmini_core_config(source)
    bound = macmini_core_config(source, require_bound_ingest_tokens=True)

    assert "REQUIRE_BOUND" not in core_module.render("graphyard.env.j2", cfg, secrets_values())
    assert core_module.render("graphyard.env.j2", bound, secrets_values()).endswith(
        "\n\nGRAPHYARD_REQUIRE_BOUND_INGEST_TOKENS=true\n"
    )
    assert mutating(deploy(cfg, converged(cfg))) == []
    assert mutating(deploy(bound, converged(cfg))) == [
        "Render Graphyard environment file",
        "Run Django migrations",
        "Collect static files",
        "Apply declarative metric collection specs",
        "Restart graphyard-web.service",
        "Restart graphyard-agent.service",
    ]


@pytest.mark.parametrize("value", ["true", 1, "yes"])
def test_bound_ingest_tokens_switch_takes_only_a_boolean(source: Path, value: object) -> None:
    with pytest.raises(ConfigValidationError):
        macmini_core_config(source, require_bound_ingest_tokens=value)


def test_missing_static_files_are_collected(cfg: GraphyardConfig) -> None:
    responses = converged(cfg)
    responses["collectstatic --noinput --dry-run"] = ["pending"]

    run = deploy(cfg, responses)

    assert mutating(run) == ["Collect static files"]


def test_pending_migration_runs_migrate_only(cfg: GraphyardConfig) -> None:
    responses = converged(cfg)
    responses["migrate --check --plan"] = ["pending"]

    assert mutating(deploy(cfg, responses)) == ["Run Django migrations", "Apply declarative metric collection specs"]


def test_retention_drift_updates_the_bucket(cfg: GraphyardConfig) -> None:
    responses = converged(cfg)
    responses["influx bucket list"] = ["0123abcd 0"]

    run = deploy(cfg, responses)

    assert mutating(run) == ["Update bucket retention when it drifts"]
    assert any("influx bucket update --id" in c for c in run.executed_commands)


@pytest.mark.parametrize("bucket_state", ["missing", "present"])
def test_health_export_bucket_is_created_only_when_missing(cfg: GraphyardConfig, bucket_state: str) -> None:
    secrets = secrets_values(health_export_token="fixture_" * 5)
    responses = converged(cfg, secrets)
    responses = {"--name graphyard_health": [bucket_state], **responses}

    run = deploy(cfg, responses, secrets)

    expected = ["Create the private Health Auto Export bucket when missing"] if bucket_state == "missing" else []
    assert mutating(run) == expected
    assert any("influx bucket list --org graphyard --name graphyard_health" in c for c in run.fact_commands)
    assert any("influx bucket create --org graphyard --name graphyard_health" in c for c in run.executed_commands) == (
        bucket_state == "missing"
    )
    assert all(secrets["health_export_token"] not in command for command in run.executed_commands)


def test_missing_grafana_flux_token_is_created_on_the_host(cfg: GraphyardConfig) -> None:
    responses = converged(cfg)
    responses["graphyard-grafana check"] = ["missing"]

    run = deploy(cfg, responses)

    assert mutating(run) == [
        "Create Grafana's Flux read token when missing",
        "Restart the Graphyard runtime for the Flux read token",
    ]
    ensure, stdin = next((command, stdin) for command, stdin in run.stdin if "graphyard-grafana ensure" in command)
    assert stdin == f"{SECRETS['influx_token']}\n"
    assert SECRETS["influx_token"] not in ensure
    assert ensure.endswith(
        "http://127.0.0.1:8086 graphyard graphyard graphyard-grafana-flux-read /etc/graphyard/grafana-flux.env"
        " graphyard-grafana ensure"
    )
    assert any("systemctl restart graphyard-runtime" in c for c in run.executed_commands)
    assert_no_secret_leaks(run)


def test_grafana_without_the_recorded_flux_token_is_restarted_only(cfg: GraphyardConfig) -> None:
    responses = converged(cfg)
    responses["graphyard-grafana check"] = ["stale"]

    run = deploy(cfg, responses)

    assert mutating(run) == ["Restart the Graphyard runtime for the Flux read token"]
    assert not any("graphyard-grafana ensure" in command for command, _ in run.stdin)


def test_flux_env_file_follows_env_dir(source: Path) -> None:
    cfg = macmini_core_config(source, env_dir="/srv/graphyard-env")

    assert str(cfg.grafana_flux_env_path) == "/srv/graphyard-env/grafana-flux.env"
    compose = core_module.render("docker-compose.yml.j2", cfg, secrets_values())
    assert '- path: "/srv/graphyard-env/grafana-flux.env"' in compose


def test_flux_env_file_is_not_configurable(source: Path) -> None:
    with pytest.raises(ConfigValidationError):
        macmini_core_config(source, grafana={"flux_env_path": "/etc/graphyard/graphyard.env"})


@pytest.mark.parametrize(
    ("stdout", "status", "accepted"),
    [
        ("2.24.0\n", 0, True),
        ("v5.8.0\n", 0, True),
        ("2.24.0\n", 1, False),
        ("2.23.9\n", 0, False),
        ("2.25.3\n\n", 0, False),
        ("2.24.0-rc.1\n", 0, False),
        ("\u0662.\u0662\u0664.\u0660\n", 0, False),
        ("", 0, False),
    ],
)
def test_compose_version_preflight(
    cfg: GraphyardConfig, tmp_path: Path, stdout: str, status: int, accepted: bool
) -> None:
    import os
    import shlex
    import subprocess

    run = deploy(cfg, converged(cfg))
    preflight = next(c for c in run.executed_commands if "Docker Compose 2.24.0" in c)
    stub = tmp_path / "bin" / "docker"
    stub.parent.mkdir()
    (tmp_path / "out").write_bytes(stdout.encode())
    stub.write_text(f"#!/bin/sh\ncat {shlex.quote(str(tmp_path / 'out'))}\nexit {status}\n")
    stub.chmod(0o755)
    env = {**os.environ, "PATH": f"{stub.parent}:{os.environ['PATH']}"}
    result = subprocess.run(["sh", "-c", preflight], env=env, capture_output=True)
    assert (result.returncode == 0) is accepted


def test_token_file_aliases_and_env_dir_in_the_site_are_refused(source: Path) -> None:
    with pytest.raises(ConfigValidationError, match="compose path"):
        macmini_core_config(source, runtime={"compose_path": "//etc/graphyard/grafana-flux.env"})
    with pytest.raises(ConfigValidationError, match="env_dir"):
        macmini_core_config(source, env_dir="/opt/apps/graphyard/site/env")


def test_compose_hands_grafana_the_optional_flux_env_file(cfg: GraphyardConfig) -> None:
    compose = core_module.render("docker-compose.yml.j2", cfg, secrets_values())

    assert '- path: "/etc/graphyard/grafana-flux.env"\n        required: false' in compose


def test_retention_left_alone_when_not_applied(source: Path) -> None:
    cfg = macmini_core_config(source, influx={"retention_apply": False})
    responses = converged(cfg)
    responses["influx bucket list"] = ["0123abcd 0"]

    run = deploy(cfg, responses)

    assert mutating(run) == []
    assert not any("influx bucket" in c for c in run.executed_commands)


def test_missing_grafana_influx_login_is_created(cfg: GraphyardConfig) -> None:
    responses = converged(cfg)
    responses["influx v1 auth list"] = ["missing"]

    run = deploy(cfg, responses)

    assert mutating(run) == ["Create Grafana InfluxDB v1 auth when missing"]
    create, stdin = next(
        (command, stdin) for command, stdin in run.stdin if "/private/legacy/authorizations" in command
    )
    assert stdin == f"{SECRETS['influx_token']}\n{SECRETS['grafana_influx_password']}\n"
    assert SECRETS["grafana_influx_password"] not in create
    assert create.endswith("http://127.0.0.1:8086 graphyard graphyard grafana ensure")
    assert_no_secret_leaks(run)


def test_metric_spec_drift_applies_the_specs(cfg: GraphyardConfig) -> None:
    responses = converged(cfg)
    responses["metric_collection_spec"] = responses["metric_collection_spec"][1:]

    assert mutating(deploy(cfg, responses)) == ["Apply declarative metric collection specs"]


def test_changed_spec_secret_rewrites_and_applies(cfg: GraphyardConfig) -> None:
    old = converged(cfg)
    secrets = secrets_values(nyxmon_storage_metrics_password="graphyard-fixture-rotated")

    run = deploy(cfg, old, secrets=secrets)

    assert mutating(run) == ["Render declarative metric collection specs", "Apply declarative metric collection specs"]


def test_specs_current_compares_like_the_command() -> None:
    rendered = json.dumps(
        {
            "metric_collection_specs": [
                {"name": " a ", "spec_type": "http_json_metric", "config": {"url": "x"}},
                {"name": "b", "spec_type": "http_page_probe", "enabled": False, "interval_seconds": 30},
            ]
        }
    )

    def row(name: str, state: list[Any]) -> str:
        return f"spec {digest(name)} {digest(json.dumps(state, sort_keys=True))}"

    stored = [row("a", [True, "http_json_metric", 60, {"url": "x"}]), row("b", [False, "http_page_probe", 30, {}])]
    extra = row("c", [True, "http_page_probe", 60, {}])

    assert core_module.specs_current("\n".join(stored), rendered, prune=True)
    assert core_module.specs_current("\n".join([*stored, extra]), rendered, prune=False)
    assert not core_module.specs_current("\n".join([*stored, extra]), rendered, prune=True)
    assert not core_module.specs_current(stored[0], rendered, prune=False)


def test_without_a_runtime_there_is_no_docker(source: Path) -> None:
    cfg = core_config(source, runtime=None)
    secrets = SecretValues(REF, {k: v for k, v in SECRETS.items() if not k.startswith("grafana")})

    run = deploy(cfg, secrets=secrets)

    assert not any("docker" in c for c in run.executed_commands)
    assert "Requires=" not in run.upload(f"{UNITS}/graphyard-web.service").decode()


def test_app_units_want_the_runtime_without_stopping_with_it(cfg: GraphyardConfig) -> None:
    # The role's Wants= + After=: a stop, restart or failed start of the
    # runtime (the container CA activation stops and starts it) leaves web and
    # agent running; ops-library's runtime_deps Molecule scenario checks it
    # against systemd.
    run = deploy(cfg)

    for unit in ("graphyard-web.service", "graphyard-agent.service"):
        head = run.upload(f"{UNITS}/{unit}").decode().split("[Service]", 1)[0]
        lines = [line for line in head.splitlines() if line and not line.startswith("#")]
        assert "Wants=graphyard-runtime.service" in lines, unit
        after = [line.split("=", 1)[1].split() for line in lines if line.startswith("After=")]
        assert len(after) == 1, unit
        assert "graphyard-runtime.service" in after[0], unit
        tied = {"Requires", "Requisite", "BindsTo", "PartOf"}
        assert not [line for line in lines if line.split("=", 1)[0] in tied], unit


def test_release_refresh_off_stops_an_installed_timer(source: Path) -> None:
    cfg = macmini_core_config(source, inventory_release_sources=None)
    responses = converged(cfg)
    responses.update(fakehost.stat(f"{UNITS}/graphyard-inventory-releases.timer"))
    responses["test -e /etc/systemd/system/graphyard-inventory-releases.timer"] = ["present"]

    run = deploy(cfg, responses)

    assert "systemctl stop graphyard-inventory-releases.timer" in run.executed_commands
    assert "systemctl disable graphyard-inventory-releases.timer" in run.executed_commands


def test_skip_django_manage_runs_no_management_command(source: Path) -> None:
    cfg = macmini_core_config(source, skip_django_manage=True)
    responses = converged(cfg)
    responses["migrate --check --plan"] = ["pending"]

    run = deploy(cfg, responses)

    # The agent check reads the agent's argv (``manage.py start_agent``); it runs nothing.
    assert not any("manage.py" in c for c in run.executed_commands if "/proc/$pid/cmdline" not in c)


def test_resolve_specs_fills_the_playbooks_references() -> None:
    resolved = core_module.resolve_specs(SPECS, secrets_values())

    assert resolved[0]["config"]["access_token"] == SECRETS["homeassistant_api_token"]
    assert resolved[1]["config"]["basic_password"] == SECRETS["nyxmon_storage_metrics_password"]
    assert "basic_password_secret_ref" not in resolved[1]["config"]
    assert resolved[2]["config"]["password"] == SECRETS["homeassistant_unifi_password"]
    assert resolved[3] == SPECS[3]
    # An explicit token or password is kept; the reference is still dropped.
    kept = core_module.resolve_specs(
        [{"spec_type": "http_json_metric", "config": {"basic_password": "x", "basic_password_secret_ref": "y"}}],
        secrets_values(),
    )
    assert kept[0]["config"] == {"basic_password": "x"}


@pytest.mark.parametrize(
    ("spec", "message"),
    [
        (
            {"name": "s", "spec_type": "http_json_metric", "config": {"basic_password_secret_ref": "other"}},
            "unsupported basic_password_secret_ref",
        ),
        ({"name": "s", "spec_type": "home_assistant_sensor", "config": {}}, "homeassistant_api_token"),
    ],
)
def test_resolve_specs_refuses_unknown_or_missing_secrets(spec: dict[str, Any], message: str) -> None:
    secrets = SecretValues(REF, {k: v for k, v in SECRETS.items() if k != "homeassistant_api_token"})

    with pytest.raises(ValueError, match=message):
        core_module.resolve_specs([spec], secrets)


@pytest.mark.parametrize(
    ("changes", "message"),
    [
        ({"django_secret_key": "CHANGEME"}, "django_secret_key"),
        ({"influx_token": "replace-me"}, "influx_token"),
        ({"grafana_admin_password": ""}, "grafana_admin_password"),
        ({"inventory_monitor_token": "short"}, "inventory_monitor_token"),
        ({"grafana_influx_password": "a\nb"}, "single lines"),
        ({"django_secret_key": "synthetic-secret(key)"}, "env file unquoted"),
        ({"influx_token": "a b"}, "env file unquoted"),
        ({"django_secret_key": "x$HOME"}, "env file unquoted"),
    ],
)
def test_secrets_are_checked_before_any_connection(cfg: GraphyardConfig, changes: dict[str, str], message: str) -> None:
    with pytest.raises(ValueError, match=message):
        core_module.check_secrets(cfg, secrets_values(**changes))


def test_inventory_monitor_token_must_be_present_but_may_be_empty(cfg: GraphyardConfig) -> None:
    core_module.check_secrets(cfg, secrets_values(inventory_monitor_token=""))
    secrets = SecretValues(REF, {k: v for k, v in SECRETS.items() if k != "inventory_monitor_token"})
    with pytest.raises(ValueError, match="inventory_monitor_token"):
        core_module.check_secrets(cfg, secrets)


@pytest.mark.parametrize(
    "changes",
    [
        {"influx": {"bucket_retention": "6 months"}},
        {"metric_specs": MetricSpecs(prune=True)},
        {"web_service_name": "graphyard-agent"},
        {"source_excludes": ("--delete-excluded",)},
        {"django": {"allowed_hosts": ("a b",)}},
        {"site_path": "relative"},
    ],
)
def test_config_rejects_bad_inputs(source: Path, changes: dict[str, Any]) -> None:
    with pytest.raises(ConfigValidationError):
        core_config(source, **changes)


def test_source_must_be_a_graphyard_tree(tmp_path: Path) -> None:
    (tmp_path / "empty").mkdir()
    with pytest.raises(ConfigValidationError, match="not a Graphyard tree"):
        core_config(tmp_path / "empty")


def test_duration_seconds_follows_to_time_unit() -> None:
    assert core_module.duration_seconds("180d") == 15552000
    assert core_module.duration_seconds("0s") == 0
    assert core_module.duration_seconds("2w") == 1209600


def test_runtime_replacement_ca_store_rendering(source: Path) -> None:
    cfg = macmini_core_config(source)
    assert cfg.runtime is not None
    protected = cfg.model_copy(
        update={"runtime": cfg.runtime.model_copy(update={"ca_store_root": Path("/var/lib/managed-container-ca")})}
    )
    text = core_module.render("docker-compose.yml.j2", protected, secrets_values())
    assert text.count("create_host_path: false") == 2
    assert text.count("SSL_CERT_FILE") == 2
    assert text.count("SSL_CERT_DIR") == 2
    assert "/graphyard-influxdb" in text
    assert "/graphyard-grafana" in text


def test_runtime_preserves_configured_private_influx_data_mode(source: Path) -> None:
    cfg = macmini_core_config(source)
    cfg = cfg.model_copy(update={"influx": cfg.influx.model_copy(update={"data_dir_mode": "0700"})})
    responses = converged(cfg)
    responses["stat -c '%u %g %a' /var/lib/graphyard/influxdb2"] = ["1000 0 700"]

    run = deploy(cfg, responses)

    assert run.mutating_changed_ops == []
    assert not any("chmod 0755 /var/lib/graphyard/influxdb2" in c for c in run.executed_commands)


def test_runtime_rejects_invalid_influx_data_mode() -> None:
    from pydantic import ValidationError

    from ops_deploy.services.graphyard.core import Influx

    with pytest.raises(ValidationError):
        Influx(data_dir_mode="700; false")


def test_runtime_rejects_relative_ca_store() -> None:
    from pydantic import ValidationError

    from ops_deploy.services.graphyard.core import Runtime

    with pytest.raises(ValidationError):
        Runtime(ca_store_root=Path("relative"))


def test_missing_prepared_runtime_ca_store_aborts_before_service_changes(source: Path) -> None:
    import re

    cfg = macmini_core_config(source)
    assert cfg.runtime is not None
    protected = cfg.model_copy(
        update={"runtime": cfg.runtime.model_copy(update={"ca_store_root": Path("/var/lib/managed-container-ca")})}
    )
    responses: dict[Any, Any] = dict(fakehost.UBUNTU)
    responses[re.compile(r"test -s /var/lib/managed-container-ca/.*")] = {"success": False}
    runner = RecordingRsyncRunner()
    run = run_deploy_fake(deploy_graphyard_core, protected, secrets_values(), runner, responses=responses)
    assert not run.succeeded
    assert not run.op(PREFIX + "Require prepared CA store /var/lib/managed-container-ca/graphyard-influxdb").succeeded
    assert not run.mutating_changed_ops
    assert all("--dry-run" in call for call in runner.calls)


def test_a_missing_interpreter_is_installed_and_dry_run_before_the_sync(cfg: GraphyardConfig) -> None:
    """A release uv does not find yet cannot be dry-run while planning: install it, dry-run, then sync."""

    run = deploy(cfg, {**converged(cfg), PYTHON_FIND: []})

    assert not any("--dry-run" in c and "uv sync" in c for c in run.fact_commands)
    commands = run.executed_commands
    install = next(i for i, c in enumerate(commands) if "uv python install --no-bin 3.15.3" in c)
    sync = next(
        i
        for i, c in enumerate(commands)
        if c.endswith(f"uv sync --no-default-groups --no-dev --python {cfg.python_version}")
    )
    # uv sync --python replaces the venv before it resolves: a lock that does
    # not resolve for the pin must fail in the dry run, with the old venv kept.
    dry_run = next(i for i, c in enumerate(commands) if c.endswith(f"--python {cfg.python_version} --dry-run"))
    assert install < dry_run == sync - 1


def test_a_planned_source_change_is_not_dry_run_against_the_old_checkout(cfg: GraphyardConfig) -> None:
    """The old checkout may reject the pin the new one accepts: the step's own dry run checks the new one."""

    rsync = RecordingRsyncRunner(responses={"--dry-run": [">f.st...... uv.lock"]})
    run = deploy(cfg, converged(cfg), rsync=rsync)

    assert not any("uv sync" in c and "--dry-run" in c for c in run.fact_commands)
    (guard, sync) = [c for c in run.executed_commands if " sync " in c]
    assert guard.endswith("--dry-run")
    assert sync.endswith(f"--python {cfg.python_version}")
