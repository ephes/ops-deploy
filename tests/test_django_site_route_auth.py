"""Basic Auth on a Wagtail route (dual router) and the restore scrub unit."""

from pathlib import Path
from typing import Any

import bcrypt
import pytest
import yaml

from ops_deploy.core import ConfigValidationError
from ops_deploy.helpers.traefik import existing_hash
from ops_deploy.services.django_site import DbWorker, RestoreScrub, Route, RouteAuth
from ops_deploy.services.django_site.config import Checks, DjangoSiteConfig, PostgresDb, Steps, UrlCheck
from ops_deploy.services.django_site.deploy import (
    PLACEHOLDER_HASH,
    render_site_route,
    restore_databases,
    restore_migrate_script,
    restore_scrub_script,
    restore_scrub_sql,
    restore_switch_back_sql,
    restore_switch_sql,
    restore_units,
    route_basic_auth,
)
from ops_deploy.services.django_site.render import render
from tests.django_site_fixtures import values
from tests.test_django_site import deploy
from tests.test_django_site_postgres import config, facts

RANGES = ("100.64.0.0/10", "fd7a:115c:a1e0::/48")
HOST_RULE = "Host(`school.staging.example.com`) || Host(`design.staging.example.com`)"
SCRUB_SQL = "TRUNCATE TABLE django_session;\n"


def auth_route(**changes: Any) -> Route:
    return Route(
        fqdn="school.staging.example.com",
        host_rule=HOST_RULE,
        wagtail=True,
        auth=RouteAuth(internal_ip_ranges=RANGES),
        **changes,
    )


def secrets_for(cfg: Any) -> Any:
    return values(
        cfg,
        postgres_password="fixture-password",
        basic_auth_user="admin",
        basic_auth_password="synthetic-basic-auth-password",
    )


def test_route_needs_exactly_one_of_public_reason_and_auth() -> None:
    with pytest.raises(ValueError, match="exactly one"):
        Route(fqdn="a.example.com", host_rule="Host(`a.example.com`)", wagtail=True)
    with pytest.raises(ValueError, match="exactly one"):
        auth_route(public_reason="Public")
    with pytest.raises(ValueError, match="Wagtail"):
        Route(
            fqdn="a.example.com",
            host_rule="Host(`a.example.com`)",
            auth=RouteAuth(internal_ip_ranges=RANGES),
        )


@pytest.mark.parametrize("ranges", [(), ("not-a-network",), ("100.64.0.1/10",)])
def test_auth_needs_internal_networks(ranges: tuple[str, ...]) -> None:
    with pytest.raises(ValueError, match="internal_ip_ranges"):
        RouteAuth(internal_ip_ranges=ranges)


def test_auth_route_is_a_dual_router(tmp_path: Path) -> None:
    cfg = config(tmp_path, route=auth_route())
    assert cfg.required_secret_keys[-2:] == ("basic_auth_user", "basic_auth_password")
    text = render_site_route(cfg, route_basic_auth(cfg, secrets_for(cfg)), PLACEHOLDER_HASH)
    doc = yaml.safe_load(text)
    routers = doc["http"]["routers"]
    internal, external = routers["marina-int"], routers["marina-secure"]
    assert internal["priority"] == 120
    assert internal["rule"] == (f"({HOST_RULE}) && (ClientIP(`100.64.0.0/10`) || ClientIP(`fd7a:115c:a1e0::/48`))")
    assert "marina-auth" not in internal["middlewares"]
    assert external["priority"] == 100
    assert external["rule"] == HOST_RULE
    assert external["middlewares"][0] == "marina-auth"
    assert internal["middlewares"] == external["middlewares"][1:]
    assert internal["service"] == external["service"] == "marina"
    # The unlogged twins keep Basic Auth and the order: internal first, and each
    # before the logged router of its kind.
    unlogged_int, unlogged = routers["marina-unlogged-int"], routers["marina-unlogged-secure"]
    assert unlogged_int["rule"].endswith(" && (ClientIP(`100.64.0.0/10`) || ClientIP(`fd7a:115c:a1e0::/48`))")
    assert unlogged_int["priority"] > internal["priority"] > unlogged["priority"] > external["priority"]
    assert unlogged_int["middlewares"] == internal["middlewares"]
    assert unlogged["middlewares"] == external["middlewares"]
    auth = doc["http"]["middlewares"]["marina-auth"]["basicAuth"]
    assert auth["removeHeader"] is True
    assert auth["users"] == [f"admin:{PLACEHOLDER_HASH}"]
    # The helper finds the deployed hash again (it keeps one that still verifies).
    assert existing_hash(text.splitlines(), "admin") == PLACEHOLDER_HASH
    assert "Public website, no Basic Auth" not in text


def test_public_route_is_unchanged_by_the_auth_support(tmp_path: Path) -> None:
    cfg = config(
        tmp_path,
        route=Route(
            fqdn="school.example.com", host_rule="Host(`school.example.com`)", wagtail=True, public_reason="Public"
        ),
    )
    text = render("route.traefik.yml.j2", cfg)
    assert "# Public website, no Basic Auth: Public" in text
    routers = yaml.safe_load(text)["http"]["routers"]
    assert set(routers) == {"marina-secure", "marina-http", "marina-unlogged-secure", "marina-unlogged-http"}
    assert not any("priority" in router for router in routers.values())
    assert "auth" not in text.split("middlewares:", 2)[1]


def test_auth_route_deploy_writes_a_verifying_hash_without_diff(tmp_path: Path) -> None:
    cfg = config(tmp_path, route=auth_route())
    sec = secrets_for(cfg)
    run = deploy(cfg, sec, facts())
    commands = "\n".join(run.executed_commands)
    assert "synthetic-basic-auth-password" not in commands
    payloads = [str(p) for p in run.stdin]
    assert not any("synthetic-basic-auth-password" in p for p in payloads)
    names = [op.name for op in run.ops]
    assert "Deploy marina | Write Traefik route marina" in names


def test_auth_route_refuses_public_checks(tmp_path: Path) -> None:
    with pytest.raises(ConfigValidationError, match="Basic Auth"):
        config(tmp_path, route=auth_route(), checks=Checks(public=(UrlCheck(path="/"),)))
    with pytest.raises(ConfigValidationError, match="Basic Auth"):
        config(tmp_path, route=auth_route(), checks=Checks(csrf_path="/api/session/"))


def test_basic_auth_user_and_password_come_from_the_secrets(tmp_path: Path) -> None:
    cfg = config(tmp_path, route=auth_route())
    auth = route_basic_auth(cfg, secrets_for(cfg))
    assert auth is not None
    assert auth.user == "admin"
    assert auth.password.get_secret_value() == "synthetic-basic-auth-password"
    hashed = bcrypt.hashpw(b"synthetic-basic-auth-password", bcrypt.gensalt(rounds=4)).decode()
    text = render_site_route(cfg, auth, hashed)
    assert hashed in text
    with pytest.raises(ValueError, match="auth_hash"):
        render_site_route(cfg, auth, None)


def test_restore_scrub_unit_runs_fixed_sql_as_postgres(tmp_path: Path) -> None:
    cfg = config(tmp_path, restore_scrub=RestoreScrub(sql=SCRUB_SQL), workers=(DbWorker(unit="marina-db-worker"),))
    assert cfg.restore_scrub_unit == "marina-restore-scrub"
    unit = render("restore-scrub.service.j2", cfg)
    assert "Type=oneshot" in unit
    # The site's user, role and settings through dbshell: no password on a command line, no superuser.
    assert "User=marina" in unit
    assert "User=postgres" not in unit
    assert "ExecStart=/bin/sh /etc/ops-deploy/marina-restore-scrub.sh" in unit
    assert "DATABASE_URL" not in unit
    assert "[Install]" not in unit
    script = restore_scrub_script(cfg)
    assert script.startswith("# Managed by ops-deploy")
    assert f". {cfg.env_path}" in script
    assert (
        "manage.py dbshell -- -X -q -v ON_ERROR_STOP=1 --single-transaction -f /etc/ops-deploy/marina-restore-scrub.sql"
    ) in script
    # Every start of the site (reboot, deploy, retry) scrubs first; a failed scrub keeps it down.
    for text in (render("unit.service.j2", cfg), render("worker.service.j2", cfg, worker=cfg.workers[0])):
        assert "Requires=marina-restore-scrub.service\nAfter=marina-restore-scrub.service\n" in text
    run = deploy(cfg, values(cfg, postgres_password="fixture-password"), facts())
    names = [op.name for op in run.ops]
    assert "Deploy marina | Write /etc/ops-deploy/marina-restore-scrub.sql" in names
    assert "Deploy marina | Write /etc/ops-deploy/marina-restore-scrub.sh" in names
    scrub_unit = names.index("Deploy marina | Install systemd unit marina-restore-scrub.service")
    assert scrub_unit < names.index("Deploy marina | Install systemd unit marina.service")
    commands = "\n".join(run.executed_commands)
    assert "systemctl start marina-restore-scrub" not in commands
    assert "systemctl enable marina-restore-scrub" not in commands


def test_a_restored_copy_is_migrated_after_the_scrub(tmp_path: Path) -> None:
    cfg = config(tmp_path, restore_scrub=RestoreScrub(sql=SCRUB_SQL), steps=Steps(migrate_args=("--skip-checks",)))
    lines = render("restore-scrub.service.j2", cfg).splitlines()
    # In this order: systemd runs the second command only after the first succeeded, and
    # a failure of either fails the unit the site and the restore job wait for.
    assert [line for line in lines if line.startswith("Exec")] == [
        "ExecStart=/bin/sh /etc/ops-deploy/marina-restore-scrub.sh",
        "ExecStart=/bin/sh /etc/ops-deploy/marina-restore-migrate.sh",
    ]
    # A migration that hangs fails the unit instead of keeping the restore waiting for ever.
    assert "TimeoutStartSec=300" in lines
    # It may write what the web process may write, and nothing else.
    hardened = render("unit.service.j2", cfg.model_copy(update={"hardening": True})).splitlines()
    writable = next(line for line in hardened if line.startswith("ReadWritePaths="))
    assert writable in lines
    assert str(cfg.cache_dir) in writable

    script = restore_migrate_script(cfg)
    # The deploy's migrate step: the same directory, .env, settings and interpreter.
    assert f"cd {cfg.app_path} || exit 1\n" in script
    assert f"set -a; . {cfg.env_path}; set +a" in script
    assert f"export DJANGO_SETTINGS_MODULE={cfg.app.settings_module}" in script
    assert f"exec {cfg.venv_bin}/python manage.py migrate --noinput --skip-checks" in script

    run = deploy(cfg, values(cfg, postgres_password="fixture-password"), facts())
    names = [op.name for op in run.ops]
    migrate_script = names.index("Deploy marina | Write /etc/ops-deploy/marina-restore-migrate.sh")
    assert migrate_script < names.index("Deploy marina | Install systemd unit marina-restore-scrub.service")


def test_the_way_back_stops_a_migration_that_still_runs(tmp_path: Path) -> None:
    units = restore_units(config(tmp_path, restore_scrub=RestoreScrub(sql=SCRUB_SQL)))
    back = units["marina-restore-switch-back"]
    # "-": it must not keep the old database away.
    stop = "ExecStartPre=-+/usr/bin/systemctl stop marina-restore-scrub.service"
    assert back.index(stop) < back.index("ExecStart=/usr/bin/psql")
    assert "marina-restore-scrub.service" not in units["marina-restore-switch"]


def test_restore_switch_units_rename_fixed_databases_as_postgres(tmp_path: Path) -> None:
    cfg = config(tmp_path, restore_scrub=RestoreScrub(sql=SCRUB_SQL))
    assert isinstance(cfg.database, PostgresDb)
    live, new, kept = restore_databases(cfg)
    assert (new, kept) == (f"{live}_restore", f"{live}_pre_restore")
    units = restore_units(cfg)
    assert set(units) == {"marina-restore-scrub", "marina-restore-switch", "marina-restore-switch-back"}
    for unit, sql in (
        ("marina-restore-switch", restore_switch_sql(cfg)),
        ("marina-restore-switch-back", restore_switch_back_sql(cfg)),
    ):
        assert "Type=oneshot" in units[unit]
        assert "User=postgres" in units[unit]
        assert f"-v ON_ERROR_STOP=1 -p {cfg.database.port} -d postgres -f /etc/ops-deploy/{unit}.sql" in units[unit]
        assert "[Install]" not in units[unit]
        # Both renames in one transaction; nothing drops a database.
        assert sql.count("RENAME TO") == 2
        assert sql.index("BEGIN;\n") < sql.index("RENAME TO") < sql.rindex("COMMIT;")
        assert "DROP" not in sql.upper()
    # The site never starts them: a reboot or a deploy must not switch databases.
    assert "restore-switch" not in render("unit.service.j2", cfg)
    run = deploy(cfg, values(cfg, postgres_password="fixture-password"), facts())
    names = [op.name for op in run.ops]
    for unit in ("marina-restore-switch", "marina-restore-switch-back"):
        assert f"Deploy marina | Write /etc/ops-deploy/{unit}.sql" in names
        assert f"Deploy marina | Install systemd unit {unit}.service" in names
    commands = "\n".join(run.executed_commands)
    assert "systemctl start marina-restore-switch" not in commands
    assert "systemctl enable marina-restore-switch" not in commands


def test_restore_switch_names_must_fit_postgres(tmp_path: Path) -> None:
    def named(length: int) -> DjangoSiteConfig:
        cfg = config(tmp_path, restore_scrub=RestoreScrub(sql=SCRUB_SQL))
        assert isinstance(cfg.database, PostgresDb)
        database = cfg.database.model_copy(update={"name": "d" * length})
        return DjangoSiteConfig.model_validate({**dict(cfg), "database": database})

    assert all(len(name) <= 63 for name in restore_databases(named(51)))
    with pytest.raises(ValueError, match="51 characters"):
        named(52)


def test_restore_scrub_requires_postgres_and_real_sql(tmp_path: Path) -> None:
    from tests.django_site_fixtures import site_config
    from tests.marina_fixtures import make_source

    with pytest.raises(ConfigValidationError, match="PostgreSQL"):
        site_config(make_source(tmp_path), restore_scrub=RestoreScrub(sql=SCRUB_SQL))
    for sql in ("", "   \n", "SELECT 1;\0"):
        with pytest.raises(ValueError, match="sql"):
            RestoreScrub(sql=sql)


def test_no_restore_scrub_unit_without_config(tmp_path: Path) -> None:
    cfg = config(tmp_path)
    run = deploy(cfg, values(cfg, postgres_password="fixture-password"), facts())
    assert not any("restore-" in op.name for op in run.ops)
    assert "Requires=" not in render("unit.service.j2", cfg)


def test_internal_ranges_are_canonical_cidrs() -> None:
    auth = RouteAuth(internal_ip_ranges=("100.64.0.0/255.192.0.0", "FD7A:115C:A1E0::/48"))
    assert auth.internal_ip_ranges == ("100.64.0.0/10", "fd7a:115c:a1e0::/48")
    with pytest.raises(ValueError, match="scoped"):
        RouteAuth(internal_ip_ranges=("fe80::%eth0/64",))


def test_restore_scrub_sql_guards_database_and_role(tmp_path: Path) -> None:
    cfg = config(tmp_path, restore_scrub=RestoreScrub(sql=SCRUB_SQL))
    sql = restore_scrub_sql(cfg)
    assert sql.endswith(SCRUB_SQL)
    guard = sql[: -len(SCRUB_SQL)]
    db = cfg.database
    assert isinstance(db, PostgresDb)
    # Checked in the scrub's own session, before the configured SQL, in its transaction.
    assert f"pg_catalog.current_database() OPERATOR(pg_catalog.=) '{db.name}'" in guard
    assert f"session_user OPERATOR(pg_catalog.=) '{db.user}'" in guard
    assert f"current_user OPERATOR(pg_catalog.=) '{db.user}'" in guard
    assert f"pg_catalog.inet_server_port() OPERATOR(pg_catalog.=) {db.port}" in guard
    assert "ARRAY['127.0.0.1', '::1']" in guard
    assert f"pg_catalog.pg_has_role('{db.user}', r.oid, 'MEMBER')" in guard
    assert "IF NOT COALESCE(" in guard


def test_restore_scrub_guard_takes_an_explicit_address_only(tmp_path: Path) -> None:
    cfg = config(tmp_path, restore_scrub=RestoreScrub(sql=SCRUB_SQL))
    assert isinstance(cfg.database, PostgresDb)
    explicit = cfg.model_copy(update={"database": cfg.database.model_copy(update={"host": "127.0.0.1"})})
    guard = restore_scrub_sql(explicit)
    assert "ANY (ARRAY['127.0.0.1'])" in guard
    assert "::1" not in guard
    assert "RAISE EXCEPTION" in guard
    assert "BEGIN;" not in guard
    assert "COMMIT" not in guard
