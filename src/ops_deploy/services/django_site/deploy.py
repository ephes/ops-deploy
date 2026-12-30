"""The step sequence every Django/Wagtail site shares.

A step runs when its input changed or a read-only probe says it is owed, so a
converged deploy changes nothing. Markers in ``/var/lib/ops-deploy/<service>/``,
written before the changes they stand for and removed when a run completed,
make the next run finish what a failed one left undone:

- ``.ops-deploy-pending``: the source or the dependencies changed; the steps
  they gate (migrations, static files, triggered step groups) and the restart
  are owed.
- ``.ops-deploy-restart-<unit>``: something the unit reads changed (``.env``,
  the launcher, the unit file, the user's primary group, the frontend's
  build); the restart is owed.

The directory is root's (``0700``, created by the first marker): no sync of
either tool touches it, so the markers survive a deploy that synced with
``--delete`` and then failed, and the service user cannot plant a symlink
that a root ``touch`` or write would follow.
"""

from __future__ import annotations

import re
import shlex
from collections.abc import Callable, Mapping
from io import StringIO
from pathlib import PurePosixPath
from typing import cast

from pydantic import SecretStr
from pyinfra import host
from pyinfra.api import deploy
from pyinfra.api.operation import OperationMeta
from pyinfra.facts.files import Directory, FileContents
from pyinfra.operations import apt, files, server, systemd
from pyinfra.operations.util import any_changed

from ops_deploy.core.config import UNIX_USER_PATTERN
from ops_deploy.core.rsync import RsyncRunner, subprocess_rsync_runner
from ops_deploy.core.secrets import SecretValues
from ops_deploy.helpers import (
    TraefikRoute,
    http_check,
    record_source,
    service_rollout,
    system_user,
    systemd_unit,
    traefik_route,
    wait_port,
)
from ops_deploy.helpers.checks import mark_read_only
from ops_deploy.helpers.postgres import postgres_database
from ops_deploy.helpers.probes import probe, verify_probe
from ops_deploy.helpers.systemd import UNIT_DIR
from ops_deploy.helpers.traefik import DYNAMIC_DIR, BasicAuth
from ops_deploy.ops import secret_file, secret_stdin, sync_tree
from ops_deploy.services._echoport import upsert_target
from ops_deploy.services._gunicorn import require_gunicorn_forwarder_headers
from ops_deploy.services._python_security import require_lock_floors, verify_trust
from ops_deploy.services._traefik_routes import route_put
from ops_deploy.services.django_site import frontend
from ops_deploy.services.django_site.config import (
    TIMER_STATE_DIR,
    UNIT_PATTERN,
    DjangoSiteConfig,
    EnsureSuperuser,
    ManageTimer,
    NextStandalone,
    PostgresDb,
    StepGroup,
)
from ops_deploy.services.django_site.django import (
    bootstrap_superuser,
    deps_probe,
    ensure_superuser,
    fact,
    manage,
    manage_script,
    migrations_probe,
    python_install_command,
    python_present,
    recollect_static,
    site_shell,
    static_collected,
    stdin_env,
    uv_command,
)
from ops_deploy.services.django_site.public import public_checks
from ops_deploy.services.django_site.render import MANAGED, render, render_env, resolve
from ops_deploy.services.django_site.tasks_endpoint import deploy_tasks_endpoint, tasks_endpoint_password

PENDING = ".ops-deploy-pending"
RESTART = ".ops-deploy-restart-{unit}"
# The old primary group while its files still move (see _primary_group).
REGROUP = ".ops-deploy-regroup"
# Root's directory for the markers, one per site.
STATE_ROOT = PurePosixPath("/var/lib/ops-deploy")


class SiteRoute(TraefikRoute):
    """The route file is ``<unit>.traefik.yml``, not the helper's ``<name>.yml``."""

    @property
    def path(self) -> PurePosixPath:
        return DYNAMIC_DIR / f"{self.name}.traefik.yml"


# Renders a Basic Auth route before any operation (every value checked); the
# real hash is resolved per host when the route is written.
PLACEHOLDER_HASH = "$2y$05$" + "." * 53


def route_basic_auth(cfg: DjangoSiteConfig, secrets: SecretValues) -> BasicAuth | None:
    auth = cfg.route.auth
    if auth is None:
        return None
    return BasicAuth(user=resolve(auth.user, secrets), password=SecretStr(resolve(auth.password, secrets)))


def render_site_route(cfg: DjangoSiteConfig, basic_auth: BasicAuth | None, auth_hash: str | None) -> str:
    if (basic_auth is None) != (auth_hash is None):
        raise ValueError("auth_hash must be given exactly when the route has Basic Auth")
    return render(
        "route.traefik.yml.j2",
        cfg,
        auth_user=basic_auth.user if basic_auth else None,
        auth_hash=auth_hash,
    )


def _root_script(cfg: DjangoSiteConfig, *command: str) -> str:
    """A ``manage.py`` command as a root-owned script below ``/etc/ops-deploy``, for a unit's ``/bin/sh``."""

    return f"# {MANAGED}\ncd {shlex.quote(str(cfg.app_path))} || exit 1\n{manage_script(cfg, *command)}\n"


def restore_scrub_script(cfg: DjangoSiteConfig) -> str:
    """``/etc/ops-deploy/<unit>-restore-scrub.sh``: the scrub SQL through ``manage.py dbshell``."""

    psql_args = ("-X", "-q", "-v", "ON_ERROR_STOP=1", "--single-transaction", "-f", str(cfg.restore_scrub_sql_path))
    return _root_script(cfg, "dbshell", "--", *psql_args)


def restore_migrate_script(cfg: DjangoSiteConfig) -> str:
    """``/etc/ops-deploy/<unit>-restore-migrate.sh``: the deploy's migrate step, for the restored schema."""

    return _root_script(cfg, "migrate", "--noinput", *cfg.steps.migrate_args)


def timer_marker(service_name: str) -> str:
    """The line that says which site a ``.timer`` file belongs to (see :func:`_retired_timers`)."""

    return f"# django_site timer: {service_name}"


def timer_files(cfg: DjangoSiteConfig, timer: ManageTimer) -> tuple[str, str, str]:
    """The script, the service and the timer unit of one ``timers`` entry."""

    return (
        _root_script(cfg, *timer.argv),
        render("timer.service.j2", cfg, timer=timer, pending=_marker(cfg, PENDING)),
        render("timer.timer.j2", cfg, timer=timer, marker=timer_marker(cfg.service_name)),
    )


def restore_scrub_sql(cfg: DjangoSiteConfig) -> str:
    """``/etc/ops-deploy/<unit>-restore-scrub.sql``: a session guard, then the configured SQL.

    The guard runs in the scrub's own session and transaction, whatever the site's
    settings resolve to. It proceeds only on the configured local endpoint (loopback,
    configured port), in the configured database, with session and effective user the
    configured role, and when that role is no superuser and no member of one (restored
    triggers must not run with superuser rights). Every name is schema-qualified, so
    restored schemas cannot shadow it, and a NULL anywhere refuses.
    """

    assert cfg.restore_scrub is not None
    assert isinstance(cfg.database, PostgresDb)
    db = cfg.database  # names are validated identifiers: no quotes to escape
    eq = "OPERATOR(pg_catalog.=)"
    # ``localhost`` may resolve to either loopback address; an explicit address is the only one.
    addresses = ("127.0.0.1", "::1") if db.host == "localhost" else (db.host,)
    address_list = ", ".join(f"'{a}'" for a in addresses)
    checks = (
        f"pg_catalog.current_database() {eq} '{db.name}'",
        f"session_user {eq} '{db.user}'",
        f"current_user {eq} '{db.user}'",
        f"pg_catalog.inet_server_port() {eq} {db.port}",
        f"pg_catalog.host(pg_catalog.inet_server_addr()) {eq} ANY (ARRAY[{address_list}])",
        "NOT EXISTS (SELECT FROM pg_catalog.pg_roles r WHERE r.rolsuper"
        f" AND pg_catalog.pg_has_role('{db.user}', r.oid, 'MEMBER'))",
    )
    condition = "\n      AND ".join(checks)
    return (
        f"-- {MANAGED}\n"
        "DO $restore_scrub_guard$\n"
        "BEGIN\n"
        f"  IF NOT COALESCE(\n      {condition}, false) THEN\n"
        "    RAISE EXCEPTION 'restore scrub refused: unexpected endpoint, database or role, or a superuser role';\n"
        "  END IF;\n"
        "END\n"
        "$restore_scrub_guard$;\n"
    ) + cfg.restore_scrub.sql


def restore_databases(cfg: DjangoSiteConfig) -> tuple[str, str, str]:
    """The live database, the one a restore loads and the name the old one gets.

    The Echoport runners use the same names (``_staging_postgres_restore.py.j2``).
    """

    assert isinstance(cfg.database, PostgresDb)
    name = cfg.database.name
    return name, f"{name}_restore", f"{name}_pre_restore"


def _rename_databases(*pairs: tuple[str, str]) -> str:
    """Both renames or none; a rename needs a database without sessions."""

    names = ", ".join(f"'{old}'" for old, _ in pairs)  # validated identifiers: no quotes to escape
    renames = "".join(f'ALTER DATABASE "{old}" RENAME TO "{new}";\n' for old, new in pairs)
    return (
        "BEGIN;\n"
        f"SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE datname IN ({names}) \\g /dev/null\n"
        f"{renames}COMMIT;\n"
    )


def restore_switch_sql(cfg: DjangoSiteConfig) -> str:
    """``<unit>-restore-switch.sql``: check the new database as the site's role, then rename both."""

    assert isinstance(cfg.database, PostgresDb)
    live, new, kept = restore_databases(cfg)
    return (
        f"-- {MANAGED}\n"
        f'\\connect "{new}"\n'
        f'SET ROLE "{cfg.database.user}";\n'
        "DO $check$\n"
        "DECLARE\n  t record;\n  n bigint;\n  total bigint := 0;\n"
        "BEGIN\n"
        "  FOR t IN SELECT schemaname, tablename FROM pg_catalog.pg_tables WHERE schemaname = 'public' LOOP\n"
        "    EXECUTE pg_catalog.format('SELECT count(*) FROM %I.%I', t.schemaname, t.tablename) INTO n;\n"
        "    total := total + n;\n"
        "  END LOOP;\n"
        "  IF total = 0 THEN\n"
        "    RAISE EXCEPTION 'the restored database holds no rows';\n"
        "  END IF;\n"
        "END\n"
        "$check$;\n"
        "\\connect postgres\n"
    ) + _rename_databases((live, kept), (new, live))


def restore_switch_back_sql(cfg: DjangoSiteConfig) -> str:
    """``<unit>-restore-switch-back.sql``: undo the switch; nothing to do when it did not happen.

    The runner drops the kept database of the previous restore right before
    the switch, so one that exists is the database this restore replaced.
    """

    live, new, kept = restore_databases(cfg)
    return (
        f"-- {MANAGED}\n"
        f"SELECT EXISTS (SELECT FROM pg_database WHERE datname = '{kept}') AS switched \\gset\n"
        "\\if :switched\n" + _rename_databases((live, new), (kept, live)) + "\\endif\n"
    )


def restore_units(cfg: DjangoSiteConfig) -> dict[str, str]:
    """The rendered oneshots of ``restore_scrub`` by unit name."""

    new = restore_databases(cfg)[1]
    texts = {cfg.restore_scrub_unit: render("restore-scrub.service.j2", cfg)}
    for unit, back in ((cfg.restore_switch_unit, False), (cfg.restore_switch_back_unit, True)):
        path = cfg.restore_switch_sql_path(unit)
        texts[unit] = render("restore-switch.service.j2", cfg, back=back, new=new, sql_path=path)
    return texts


def _etc_dir() -> None:
    files.directory(name="Ensure /etc/ops-deploy", path="/etc/ops-deploy", user="root", group="root", mode="0755")


def _retired_timers(cfg: DjangoSiteConfig) -> None:
    """Remove this site's timers that the config no longer has; refuse a name another site uses.

    A ``.timer`` file names its site and is removed last, so a run that stopped
    half-way finds it again.
    """

    owner_line = timer_marker("")
    owners = {}
    for line in fact(f"grep -H {shlex.quote('^' + owner_line)} {UNIT_DIR}/*.timer 2>/dev/null || true").splitlines():
        path, _, owner = line.partition(f":{owner_line}")
        owners[PurePosixPath(path).stem] = owner
    configured = {t.unit for t in cfg.timers}
    for unit in sorted(set(cfg.service_units) & owners.keys()):
        if owners[unit] != cfg.service_name:
            raise ValueError(f"{unit}.timer belongs to the site {owners[unit]}")
    for unit in sorted(u for u, owner in owners.items() if owner == cfg.service_name and u not in configured):
        if not re.fullmatch(UNIT_PATTERN, unit):
            raise ValueError(f"{UNIT_DIR} has a timer of {cfg.service_name} with an unexpected name")
        server.shell(
            name=f"Remove {unit}.timer",
            commands=[
                f"systemctl disable --now {unit}.timer",
                # The time of the last run: a timer that comes back must not make up for missed runs at once.
                f"systemctl clean --what=state {unit}.timer",
                f"systemctl stop {unit}.service 2>/dev/null || true",
                f"systemctl reset-failed {unit}.service 2>/dev/null || true",
                # keep_success: a timer that comes back must not start with an old success.
                f"rm -rf {TIMER_STATE_DIR / unit}",
                f"rm -f {UNIT_DIR}/{unit}.service /etc/ops-deploy/{unit}.sh",
                f"rm -f {UNIT_DIR}/{unit}.timer",
                "systemctl daemon-reload",
            ],
        )


def _restore_units(cfg: DjangoSiteConfig, unit_texts: Mapping[str, str]) -> None:
    """The scrub's and the switch's files and oneshot units (never enabled or started here)."""

    for path, text in (
        (cfg.restore_scrub_sql_path, restore_scrub_sql(cfg)),
        (cfg.restore_scrub_script_path, restore_scrub_script(cfg)),
        (cfg.restore_migrate_script_path, restore_migrate_script(cfg)),
        (cfg.restore_switch_sql_path(cfg.restore_switch_unit), restore_switch_sql(cfg)),
        (cfg.restore_switch_sql_path(cfg.restore_switch_back_unit), restore_switch_back_sql(cfg)),
    ):
        files.put(name=f"Write {path}", src=StringIO(text), dest=str(path), user="root", group="root", mode="0644")
    units = [systemd_unit(name, text) for name, text in unit_texts.items()]
    systemd.daemon_reload(name=f"Reload systemd for {cfg.restore_scrub_unit}", _if=any_changed(*units))


def state_dir(cfg: DjangoSiteConfig) -> PurePosixPath:
    return STATE_ROOT / cfg.service_name


def _marker(cfg: DjangoSiteConfig, name: str) -> str:
    return shlex.quote(str(state_dir(cfg) / name))


def _touch(cfg: DjangoSiteConfig, name: str) -> str:
    """Create the root-only state directory if needed, then the marker ``name`` in it."""

    return f"install -d -o root -g root -m 0700 {shlex.quote(str(state_dir(cfg)))} && touch {_marker(cfg, name)}"


def markers_command(cfg: DjangoSiteConfig) -> str:
    """Lists the markers an earlier run left because it stopped before its end."""

    state = shlex.quote(str(state_dir(cfg)))
    return f"ls -1A {state} 2>/dev/null | grep -x -e {PENDING} -e '.ops-deploy-restart-.*' || true"


def _no_site_markers(cfg: DjangoSiteConfig) -> None:
    """Stops before any change when the site holds markers of an older deploy that kept them there.

    That deploy (the split-site module before django_site) stopped before its
    end; its work is not one django_site can tell from its own markers.
    """

    site = shlex.quote(str(cfg.site_path))
    found = fact(
        f"ls -1A {site} 2>/dev/null | grep -x -e .ops-deploy-collectstatic -e {PENDING} -e '.ops-deploy-restart-.*' "
        "|| true"
    ).split()
    if found:
        raise ValueError(
            f"{cfg.site_path} holds {', '.join(found)} from an older deploy that stopped early: finish it first"
        )


def _mark(cfg: DjangoSiteConfig, name: str, marker: str, *, when: Callable[[], bool]) -> OperationMeta:
    """Write ``marker`` when ``when()`` says so (evaluated while executing, so it may read later ops)."""

    return server.shell(name=name, commands=[_touch(cfg, marker)], _if=when)


def _site_owned(cfg: DjangoSiteConfig) -> OperationMeta:
    """A recursive ``chown`` of the site, only when something in it has another owner."""

    site = shlex.quote(str(cfg.site_path))
    wrong = f"find {site} \\( ! -user {cfg.user} -o ! -group {cfg.group_name} \\) -print -quit"
    pending = fact(f"{wrong} 2>/dev/null || true")
    return server.shell(
        name="Set ownership of the site tree",
        commands=[f"chown -hR {cfg.user}:{cfg.group_name} {site}"],
        _if=lambda: bool(pending),
    )


def _primary_group(cfg: DjangoSiteConfig) -> list[OperationMeta]:
    """Make the service group the user's primary group, and move the user's files to it.

    ``system_user`` leaves an existing user alone; a user an older deploy
    created with another primary group (the Ansible roles' ``users``) writes
    its uploads, cache and bytecode with that group, and every run repairs
    them again. ``usermod -g`` changes the group and, like every Linux
    ``usermod``, also moves the files in the home that carry the old group,
    whoever owns them and across mount points. So it runs only when every
    such file belongs to the user and nothing is mounted below the home;
    otherwise the deploy stops before any change. Then the user's own files
    with the old group in the site (when it is outside the home) and the home
    get the service group (``find -xdev``, symlinks themselves).

    ``.ops-deploy-regroup`` in the state directory holds the old group from before ``usermod``
    until the move succeeded, so a run that stopped in between finishes the
    move. The running processes keep the old group until the unit restarts:
    both operations count as something the unit reads.
    """

    user, group = cfg.user, cfg.group_name
    marker = _marker(cfg, REGROUP)
    # Group name, then the home passwd records (usermod works on that one).
    account = fact(f"id -gn {shlex.quote(user)} 2>/dev/null && getent passwd {shlex.quote(user)} | cut -d: -f6 || true")
    current, _, passwd_home = account.partition("\n")
    owed = fact(f"cat {marker} 2>/dev/null || true")
    old = current if current and current != group else owed
    if not old:
        return []
    if not re.fullmatch(UNIX_USER_PATTERN, old):
        raise ValueError(f"{user}'s old primary group has an unexpected name")
    roots = " ".join(
        shlex.quote(str(root))
        for root in (cfg.home, *([] if cfg.site_path.is_relative_to(cfg.home) else [cfg.site_path]))
    )
    ops = []
    if old == current:
        if passwd_home.strip() != str(cfg.home):
            raise ValueError(f"{user}'s home in passwd is not {cfg.home}: fix the primary group by hand")
        home = shlex.quote(f"{cfg.home}/")
        foreign = fact(
            f"find {shlex.quote(str(cfg.home))} -group {old} ! -user {user} -print -quit 2>/dev/null || true"
        )
        mounts = fact(f"awk -v h={home} 'index($2, h) == 1 {{print $2}}' /proc/mounts")
        if foreign or mounts:
            raise ValueError(
                f"{user}'s primary group is {old}, not {group}, and usermod would also move "
                f"{'files of other owners' if foreign else 'files on other mounts'} in {cfg.home}: "
                "fix the group by hand"
            )
        ops.append(
            server.shell(
                name=f"Make {group} the primary group of {user}",
                commands=[f"{_touch(cfg, REGROUP)} && echo {old} > {marker}", f"usermod -g {group} {user}"],
            )
        )
    ops.append(
        server.shell(
            name=f"Move {user}'s files from group {old} to {group}",
            commands=[f"find {roots} -xdev -user {user} -group {old} -exec chgrp -h {group} {{}} +", f"rm -f {marker}"],
        )
    )
    return ops


def _fish(cfg: DjangoSiteConfig) -> None:
    config_dir = cfg.home / ".config"
    # A missing ``~/.config`` is created as the service user; an existing one
    # (live hosts have ``<user>:root``) is never touched.
    if not host.get_fact(Directory, path=str(config_dir)):
        files.directory(
            name=f"Ensure directory {config_dir}",
            path=str(config_dir),
            user=cfg.user,
            group=cfg.group_name,
            mode="0755",
        )
    fish_dir = config_dir / "fish"
    files.directory(
        name=f"Ensure directory {fish_dir}", path=str(fish_dir), user=cfg.user, group=cfg.group_name, mode="0755"
    )
    files.put(
        name="Write fish config",
        src=StringIO(render("config.fish.j2", cfg)),
        dest=str(fish_dir / "config.fish"),
        user=cfg.user,
        group=cfg.group_name,
        mode="0644",
    )


def _step_group(
    cfg: DjangoSiteConfig, group: StepGroup, triggers: dict[str, Callable[[], bool]], secrets: SecretValues
) -> None:
    """One ``steps.extra`` group, gated by its triggers, its marker and ``when``."""

    left = False
    if group.marker:
        left = fact(f"test -e {_marker(cfg, group.marker)} && echo pending || true") == "pending"
    done = f"{group.marker}-done" if group.when == "first" else ""
    complete = bool(done) and fact(f"test -e {_marker(cfg, done)} && echo present || true") == "present"
    gate = [triggers[trigger] for trigger in sorted(group.triggers)]

    def needed() -> bool:
        return (
            group.when == "always"
            or left
            or (not complete if group.when == "first" else any(happened() for happened in gate))
        )

    if group.marker:
        server.shell(name=f"Mark {group.name} pending", commands=[_touch(cfg, group.marker)], _if=needed)
    for step in group.steps:
        command = site_shell(cfg, manage_script(cfg, *step.argv, stdin_env=bool(step.stdin_env)))
        if step.stdin_env:
            secret_stdin(
                name=step.name,
                command=command,
                content=stdin_env({entry.key: resolve(entry.value, secrets) for entry in step.stdin_env}),
                _if=needed,
            )
        else:
            server.shell(name=step.name, commands=[command], _if=needed)
    if done:
        server.shell(name=f"Record {group.name} completed", commands=[_touch(cfg, done)], _if=needed)
    if group.marker:
        server.shell(name=f"Clear {group.name} marker", commands=[f"rm -f {_marker(cfg, group.marker)}"], _if=needed)


def deploy_django_site(
    cfg: DjangoSiteConfig, secrets: SecretValues, rsync: RsyncRunner = subprocess_rsync_runner
) -> None:
    """Deploy one site; the operations are named ``Deploy <service_name> | ...``."""

    # Named per call, so a site's operations read like the ones of its old module.
    named = cast(
        Callable[[DjangoSiteConfig, SecretValues, RsyncRunner], None], deploy(f"Deploy {cfg.service_name}")(_deploy)
    )
    named(cfg, secrets, rsync)


def _deploy(cfg: DjangoSiteConfig, secrets: SecretValues, rsync: RsyncRunner) -> None:
    name, unit, front = cfg.service_name, cfg.unit_name, cfg.frontend
    # Everything is rendered (and every value checked) before any operation.
    env_content = render_env(cfg, secrets)
    launcher_text = render("gunicorn.sh.j2", cfg)
    preload_text = render("gunicorn.py.j2", cfg) if cfg.app.preload else ""
    unit_text = render("unit.service.j2", cfg)
    basic_auth = route_basic_auth(cfg, secrets)
    route_text = render_site_route(cfg, basic_auth, PLACEHOLDER_HASH if basic_auth else None)
    restore_unit_texts = restore_units(cfg) if cfg.restore_scrub else {}
    worker_texts = [
        (w, render("worker.sh.j2", cfg, worker=w), render("worker.service.j2", cfg, worker=w)) for w in cfg.workers
    ]
    timer_texts = [(t, timer_files(cfg, t)) for t in cfg.timers]
    next_texts = (render("next.sh.j2", cfg), render("unit.service.j2", cfg, frontend_unit=True)) if front else ("", "")
    endpoint_password = tasks_endpoint_password(cfg, secrets)
    # A stale certifi/pip lock fails here, before any operation.
    require_lock_floors(cfg.source.path / cfg.app.app_dir, f"{name} source", root=cfg.source.path)

    if isinstance(cfg.database, PostgresDb):
        db = cfg.database
        # Fail closed before any mutation: never install/start the shared server.
        ready = fact(f"runuser -u postgres -- pg_isready -q -p {db.port} && echo ready || true")
        if ready != "ready":
            raise ValueError("PostgreSQL is unavailable; provision the host separately")
    if front is not None:
        frontend.require_tools(front)
    if cfg.apt_packages:
        # Before the user: its login shell may be one of them (fish).
        apt.packages(name=f"Install {name} prerequisites", packages=list(cfg.apt_packages))
    system_user(
        cfg.user,
        group=cfg.group_name,
        home=cfg.home,
        shell=cfg.shell,
        directories=[cfg.site_path, cfg.cache_dir],
        mode="0750" if cfg.private_home else "0755",
    )
    for path in cfg.data_dirs:
        files.directory(
            name=f"Ensure directory {path}", path=str(path), user=cfg.user, group=cfg.group_name, mode="0750"
        )
    if isinstance(cfg.database, PostgresDb) and cfg.media_root.is_relative_to(cfg.site_path):
        media = shlex.quote(str(cfg.media_root))
        script = (
            f"if test -L {media}; then echo invalid; "
            f"elif test -d {media}; then echo directory; "
            f"elif test -e {media}; then echo invalid; else echo missing; fi"
        )
        kind = fact(shlex.join(["sh", "-c", script]))
        if kind not in ("directory", "missing"):
            raise ValueError("media must be a real directory or an absent path")
        if kind == "missing":
            files.directory(
                name=f"Ensure directory {cfg.media_root}",
                path=str(cfg.media_root),
                user=cfg.user,
                group=cfg.group_name,
                mode="0755",
            )
    if cfg.fish:
        _fish(cfg)

    left = fact(markers_command(cfg)).split()
    _no_site_markers(cfg)
    restart_marker = RESTART.format(unit=unit)
    # Everything the unit's processes read (filled in below); a change marks
    # the restart it owes before it happens.
    unit_reads: list[OperationMeta] = []
    restart_mark = _mark(
        cfg,
        f"Mark {unit} for a restart",
        restart_marker,
        when=lambda: restart_marker in left or any(op.will_change for op in unit_reads),
    )
    # The frontend's unit: its restart marker and what its processes read.
    next_reads: list[OperationMeta] = []
    next_marker = RESTART.format(unit=front.unit) if front else ""
    next_mark = (
        _mark(
            cfg,
            f"Mark {front.unit} for a restart",
            next_marker,
            when=lambda: next_marker in left or any(op.will_change for op in next_reads),
        )
        if front
        else None
    )
    worker_reads: dict[str, list[OperationMeta]] = {w.unit: [] for w in cfg.workers}

    def worker_owed(unit: str) -> Callable[[], bool]:
        def needed() -> bool:
            return RESTART.format(unit=unit) in left or any(o.will_change for o in worker_reads[unit])

        return needed

    worker_marks = [
        _mark(cfg, f"Mark {w.unit} for a restart", RESTART.format(unit=w.unit), when=worker_owed(w.unit))
        for w in cfg.workers
    ]
    timer_units: dict[str, list[OperationMeta]] = {t.unit: [] for t in cfg.timers}

    def timer_owed(unit: str) -> Callable[[], bool]:
        def needed() -> bool:
            return RESTART.format(unit=unit) in left or any(o.will_change for o in timer_units[unit])

        return needed

    timer_marks = [
        _mark(cfg, f"Mark {t.unit}.timer for a reload", RESTART.format(unit=t.unit), when=timer_owed(t.unit))
        for t in cfg.timers
    ]
    # Before the units of this deploy: one of them may take over the name.
    _retired_timers(cfg)
    regroup = _primary_group(cfg)
    unit_reads += regroup
    next_reads += regroup
    for reads in worker_reads.values():
        reads += regroup

    # Written before the changes they stand for; the operations they watch are
    # added below (their ``will_change`` is known once planning is done).
    source_ops: list[OperationMeta] = []
    deps_owed: list[bool] = []
    pending = _mark(
        cfg,
        f"Mark the {name} source change pending",
        PENDING,
        when=lambda: PENDING in left or any(op.will_change for op in source_ops) or any(deps_owed),
    )
    code = sync_tree(
        name=f"Sync {name} source",
        src=cfg.source.path,
        dest=cfg.site_path,
        excludes=cfg.sync_excludes,
        delete=cfg.source.delete,
        runner=rsync,
        user=cfg.user,
        group=cfg.group_name,
    )
    source_ops.append(code)
    if front is not None and (middleware := frontend.install_middleware(cfg, front)) is not None:
        source_ops.append(middleware)
    if cfg.source.repair_ownership:
        _site_owned(cfg)

    if cfg.app.install_python and not python_present(cfg):
        # A missing interpreter fails the dependency probe below while planning;
        # the sync then runs and finds this one.
        server.shell(name=f"Install Python {cfg.app.python} for {cfg.user}", commands=[python_install_command(cfg)])
    deps_check = deps_probe(cfg)
    deps_state = probe(deps_check, name=f"{cfg.user} dependencies")
    # A missing or broken venv is "pending" too (uv would create it).
    deps_owed.append(deps_state != "current")
    missing_venv = fact(f"test -x {shlex.quote(str(cfg.venv_bin / 'python'))} && echo present || true") != "present"
    deps = server.shell(
        name=f"uv sync {cfg.app_path}",
        commands=[uv_command(cfg)],
        _if=lambda: missing_venv or deps_state != "current" or pending.did_change(),
    )
    if deps_state is None:
        verify_probe(deps_check, name=f"{cfg.user} dependencies", expect="current")
    verify_trust(cfg.venv_bin / "python", user=cfg.user, home=cfg.home, name=name)
    if cfg.fish:
        files.link(
            name="Link venv to .venv",
            path=str(cfg.app_path / "venv"),
            target=str(cfg.venv_path),
            user=cfg.user,
            group=cfg.group_name,
        )

    env = secret_file(
        name="Write .env", path=cfg.env_path, content=env_content, mode="0600", user=cfg.user, group=cfg.group_name
    )
    for reads in worker_reads.values():
        reads.append(env)
    if isinstance(cfg.database, PostgresDb):
        db = cfg.database
        postgres_database(
            db.name,
            owner=db.user,
            password=SecretStr(resolve(db.password, secrets)),
            port=db.port,
            manage_service=False,
        )
    if cfg.restore_scrub is not None or cfg.timers or cfg.app.preload:
        _etc_dir()
    if cfg.restore_scrub is not None:
        # Before the web and worker units, which require the scrub unit.
        _restore_units(cfg, restore_unit_texts)
    migrations_check = migrations_probe(cfg)
    migrations = probe(migrations_check, name=f"{cfg.user} migrations")
    migrate = manage(
        cfg,
        f"Run {name} migrations",
        ("migrate", *cfg.steps.migrate_args),
        gate=[pending, deps],
        force=migrations != "current",
    )
    if migrations is None:
        verify_probe(migrations_check, name=f"{cfg.user} migrations", expect="current")

    def source_changed() -> bool:
        # This run changed the source, or an earlier one that did stopped before its end.
        return PENDING in left or any(op.did_change() for op in source_ops)

    triggers = {"source": source_changed, "deps": deps.did_change, "migrate": migrate.did_change}
    for group in cfg.steps.extra:
        if group.after == "migrate":
            _step_group(cfg, group, triggers, secrets)
    before_static = [
        # The restart it owes is written down before the files change.
        *([_touch(cfg, restart_marker)] if cfg.steps.restart_after_collectstatic else []),
        *([recollect_static(cfg)] if "--clear" not in cfg.steps.collectstatic_args else []),
    ]
    static = manage(
        cfg,
        "Collect static files",
        ("collectstatic", *cfg.steps.collectstatic_args),
        gate=[pending, deps],
        force=not static_collected(cfg),
        before=" && ".join(before_static),
    )

    for static_path in cfg.steps.required_static:
        target = shlex.quote(str(cfg.app_path / static_path))
        mark_read_only(server.shell(name=f"Verify required static path {static_path}", commands=[f"test -e {target}"]))

    def restarting_static() -> bool:
        return cfg.steps.restart_after_collectstatic and static.did_change()

    if cfg.repair_cache_ownership:
        cache = shlex.quote(str(cfg.cache_dir))
        wrong = fact(
            shlex.join(
                [
                    "sh",
                    "-c",
                    f"if test -d {cache}; then find {cache} "
                    f"\\( ! -user {cfg.user} -o ! -group {cfg.group_name} \\) -print -quit; fi",
                ]
            )
        )
        server.shell(
            name="Repair cache ownership",
            commands=[f"chown -hR {cfg.user}:{cfg.group_name} {cache}"],
            _if=lambda: bool(wrong),
        )
    for group in cfg.steps.extra:
        if group.after == "collectstatic":
            _step_group(cfg, group, triggers, secrets)
    if isinstance(cfg.admin, EnsureSuperuser):
        ensure_superuser(cfg, cfg.admin, secrets)
    elif cfg.admin is not None:
        bootstrap_superuser(cfg, cfg.admin, secrets)
    built = _frontend(cfg, front, source_changed, next_marker) if front else None

    if not cfg.app.accept_forwarder_headers:
        # gunicorn.sh then passes --forwarder-headers ''.
        require_gunicorn_forwarder_headers(cfg.venv_path)
    if cfg.app.preload:
        config = str(cfg.preload_path)
        unit_reads.append(
            files.put(
                name=f"Write {config}", src=StringIO(preload_text), dest=config, user="root", group="root", mode="0644"
            )
        )
    launcher = files.put(
        name="Write gunicorn.sh",
        src=StringIO(launcher_text),
        dest=str(cfg.site_path / "gunicorn.sh"),
        user=cfg.user,
        group=cfg.group_name,
        mode="0755",
    )
    unit_op = systemd_unit(unit, unit_text)
    unit_reads += [env, launcher, unit_op]
    next_unit = _frontend_files(cfg, front, next_reads, *next_texts) if front else None
    # A leftover restart marker also reloads systemd: the unit file may be one
    # an earlier run installed and never loaded.
    service_rollout(
        unit,
        units=[unit_op, *([restart_mark] if restart_marker in left else [])],
        restart_when=[pending, deps, restart_mark, *([static] if cfg.steps.restart_after_collectstatic else [])],
    )
    for (worker, script, text), mark in zip(worker_texts, worker_marks, strict=True):
        launch = files.put(
            name=f"Write {worker.unit} launcher",
            src=StringIO(script),
            dest=str(cfg.site_path / f"{worker.unit}.sh"),
            user=cfg.user,
            group=cfg.group_name,
            mode="0755",
        )
        worker_unit = systemd_unit(worker.unit, text)
        worker_reads[worker.unit] += [launch, worker_unit]
        service_rollout(
            worker.unit,
            units=[worker_unit, *([mark] if RESTART.format(unit=worker.unit) in left else [])],
            restart_when=[pending, deps, mark],
        )
        # Type=simple can accept a start whose process exits immediately. Keep
        # restart obligations until the worker stays active without a restart.
        worker_name = shlex.quote(worker.unit + ".service")
        health = (
            f"before=$(systemctl show {worker_name} -p NRestarts --value) && sleep 2 && "
            f"systemctl is-active --quiet {worker_name} && "
            f"after=$(systemctl show {worker_name} -p NRestarts --value) && "
            '[ "$before" = "$after" ]'
        )
        mark_read_only(
            server.shell(name=f"Check worker {worker.unit} stays active", commands=[shlex.join(["sh", "-c", health])])
        )
    for (timer, (script, service, schedule)), mark in zip(timer_texts, timer_marks, strict=True):
        unit_name = f"{timer.unit}.timer"
        if not timer.enabled:
            # First, so that no run starts with a half-written or new command; one under way ends by itself.
            systemd.service(name=f"Stop and disable {unit_name}", service=unit_name, running=False, enabled=False)
        # The command itself waits for its schedule.
        timer_path = str(cfg.timer_script_path(timer))
        files.put(
            name=f"Write {timer_path}", src=StringIO(script), dest=timer_path, user="root", group="root", mode="0644"
        )
        timer_units[timer.unit] += [systemd_unit(timer.unit, service), systemd_unit(f"{timer.unit}.timer", schedule)]
        if timer.enabled and timer.keep_success:
            # Without it monitoring would see no success until the first run, hours from now.
            # An existing file keeps its time. Written as the site's user, who owns the directory.
            success = cfg.timer_success_path(timer)
            if fact(f"test -e {success} && echo present || true") != "present":
                server.shell(
                    name=f"Start counting at {success}",
                    commands=[
                        f"install -d -o {cfg.user} -g {cfg.group_name} -m 0755 {success.parent}",
                        f"runuser -u {cfg.user} -- touch {success}",
                    ],
                )
        if timer.enabled:
            service_rollout(unit_name, units=[*timer_units[timer.unit], mark])
        else:
            changed = any_changed(*timer_units[timer.unit], mark)
            systemd.daemon_reload(name=f"Reload systemd for {unit_name}", _if=changed)
    if front is not None and next_unit is not None and next_mark is not None and built is not None:
        service_rollout(
            front.unit,
            units=[next_unit, *([next_mark] if next_marker in left else [])],
            restart_when=[next_mark, built],
        )
    if cfg.route.noindex:
        route_put(
            name="Write noindex response middleware",
            src=render("noindex.traefik.yml.j2", cfg),
            dest=str(DYNAMIC_DIR / f"{cfg.route_name}-noindex.traefik.yml"),
            mode="0644",
        )

    # Never a Traefik restart: its file provider watches the directory. With
    # Basic Auth the helper resolves the hash (reusing a deployed one that still
    # verifies) and writes the file without a diff.
    route = SiteRoute(
        name=cfg.route_name,
        host=cfg.route.fqdn,
        app_port=cfg.app.port,
        app_host=cfg.route.backend,
        basic_auth=basic_auth,
        **({"internal_ip_ranges": cfg.route.auth.internal_ip_ranges} if cfg.route.auth else {}),
    )
    if basic_auth is None:
        traefik_route(route, renderer=lambda _route, _hash: route_text, restart="none")
    else:
        traefik_route(
            route, renderer=lambda _route, auth_hash: render_site_route(cfg, basic_auth, auth_hash), restart="none"
        )

    wait_port(cfg.app.port, host="127.0.0.1", retries=cfg.checks.port_retries)
    http_check(
        f"http://127.0.0.1:{cfg.app.port}{cfg.checks.path}", status=cfg.checks.statuses, host_header=cfg.route.fqdn
    )
    if front is not None:
        wait_port(front.port, host="127.0.0.1", retries=cfg.checks.port_retries)
        http_check(f"http://127.0.0.1:{front.port}{front.check_path}", status=front.check_statuses)
    public_checks(cfg)
    # Only a deploy that came up healthy records its commit and clears its markers.
    record_source(cfg.site_path, cfg.source.commit, user=cfg.user, group=cfg.group_name)
    marks = [
        *worker_marks,
        *timer_marks,
        pending,
        restart_mark,
        *([next_mark] if next_mark else []),
        *([built] if built else []),
    ]
    server.shell(
        name="Clear the pending markers",
        commands=[
            " ".join(
                [
                    "rm -f",
                    _marker(cfg, PENDING),
                    _marker(cfg, restart_marker),
                    *[_marker(cfg, RESTART.format(unit=u)) for u in (*worker_reads, *timer_units)],
                    *_next_marker(cfg),
                ]
            )
        ],
        _if=lambda: any(op.did_change() for op in marks) or restarting_static(),
    )

    # After the site is done: a failure here must not pause the frequent timers.
    if cfg.tasks_endpoint is not None:
        deploy_tasks_endpoint(cfg, cfg.tasks_endpoint, endpoint_password)

    if (echoport_target := cfg.echoport) is not None:
        upsert_target(
            {
                "name": echoport_target.name,
                "description": echoport_target.description,
                "icon": echoport_target.icon,
                "service_name": echoport_target.service_name or f"{cfg.unit_name}.service",
                "restore_owner": echoport_target.restore_owner or f"{cfg.user}:{cfg.group_name}",
                "db_path": str(echoport_target.db_path or ""),
                "backup_files": [str(path) for path in echoport_target.backup_files],
                "schedule": echoport_target.schedule,
                "schedule_policy": "set" if echoport_target.update_schedule else "keep",
            },
            name=f"Upsert Echoport backup target {echoport_target.name}",
            missing=f"Echoport must be deployed on this host before {cfg.service_name} can register its backup target",
        )


def _next_marker(cfg: DjangoSiteConfig) -> list[str]:
    return [_marker(cfg, RESTART.format(unit=cfg.frontend.unit))] if cfg.frontend else []


def _frontend(
    cfg: DjangoSiteConfig, front: NextStandalone, source_changed: Callable[[], bool], marker: str
) -> OperationMeta:
    """The build (its restart marker first), the purge and the legacy guard.

    Both follow the source only: a change of the Python dependencies alone
    neither rebuilds nor purges.
    """

    built = frontend.build(cfg, front, before=_touch(cfg, marker), when=source_changed)
    frontend.purge_public_dirs(cfg, front, after=lambda: source_changed() or built.did_change())
    if front.legacy_guard is not None:
        frontend.legacy_guard(cfg, front.legacy_guard)
    return built


def _frontend_files(
    cfg: DjangoSiteConfig, front: NextStandalone, reads: list[OperationMeta], text: str, unit_text: str
) -> OperationMeta:
    """``next.sh`` and the frontend's unit; a launcher that differs only in comments is no restart."""

    path = cfg.site_path / "next.sh"
    launcher = files.put(
        name="Write next.sh", src=StringIO(text), dest=str(path), user=cfg.user, group=cfg.group_name, mode="0755"
    )
    if frontend.code_changed(text, host.get_fact(FileContents, path=str(path))):
        reads.append(launcher)
    unit = systemd_unit(front.unit, unit_text)
    reads.append(unit)
    return unit
