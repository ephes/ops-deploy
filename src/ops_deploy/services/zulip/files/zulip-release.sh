#!/bin/bash
# zulip-release - managed by ops-deploy (zulip service), do not edit.
#
#   zulip-release prepare <version> <sha256>  download, check and build a release; the running one stays as it is
#   zulip-release switch <version>            dump the database, migrate it, start the prepared release
#   zulip-release back <version>              the way back: this release and the database from before the last switch
#   zulip-release restore <dump>              replace the database by a dump of this release or an older one (pg_dump -Fc)
#   zulip-release invite <address>            print a link with which one person makes an account, without any mail
#   zulip-release manage <command> ...        one of Zulip's management commands, as its user
#   zulip-release status                      which releases and dumps are here
#
# Zulip's migrations only run forwards. So the way back is the dump that `switch` made, and messages written since
# then are not in it. Neither `back` nor `restore` deletes anything: the replaced database stays under a new name.
set -euo pipefail
umask 022
cd /

HOME_DIR=/home/zulip
RELEASES=$HOME_DIR/deployments
STATE=/var/lib/zulip-release
LIB=/usr/local/lib/zulip-release
SECRETS=/etc/zulip/zulip-secrets.conf
log() { echo "zulip-release: $*"; }
die() { echo "zulip-release: $*" >&2; exit 1; }

as_zulip() {
    runuser -u zulip -- env -i HOME=$HOME_DIR USER=zulip LANG=C.UTF-8 LC_ALL=C.UTF-8 \
        PATH="$1/.ops-deploy/bin:/usr/local/bin:/usr/bin:/bin" "${@:2}"
}
as_postgres() { runuser -u postgres -- "$@"; }
sql() { as_postgres psql -XAtq -v ON_ERROR_STOP=1 "$@"; }

check_version() { [[ $1 =~ ^[0-9]+\.[0-9]+$ ]] || die "not a version: $1"; }
linked() { basename "$(readlink "$RELEASES/$1" 2>/dev/null || true)"; }
point() { ln -s "$RELEASES/$2" "$RELEASES/$1.new" && mv -T "$RELEASES/$1.new" "$RELEASES/$1"; }

has_tables() {
    [ "$(sql -d zulip -c "select count(*) from pg_tables where tablename = 'django_migrations'" 2>/dev/null)" = 1 ]
}

create_database() { sql -d postgres -f $LIB/database.sql >/dev/null; }

# The tools a release asks for, in the versions and with the checksums it names itself.
install_tools() {
    local src=$1 work=$2 bin=$1/.ops-deploy/bin arch goarch nodearch
    case $(uname -m) in
        x86_64) arch=x86_64 goarch=amd64 nodearch=x64 ;;
        aarch64) arch=aarch64 goarch=arm64 nodearch=arm64 ;;
        *) die "no tools for $(uname -m)" ;;
    esac
    fetch() { curl -fsSL --proto '=https' --retry 3 -o "$2" "$1" && echo "$3  $2" | sha256sum -c --quiet; }
    pinned() { python3 -I $LIB/tool-pin.py "$src" "$@"; }
    mkdir -p "$bin"
    cd "$work"

    local version sha goversion
    read -r version sha < <(pinned uv "$arch")
    fetch "https://github.com/astral-sh/uv/releases/download/$version/uv-$arch-unknown-linux-gnu.tar.gz" uv.tgz "$sha"
    tar xzf uv.tgz --strip-components=1 -C "$bin"
    read -r version sha < <(pinned node "$nodearch")
    fetch "https://nodejs.org/dist/v$version/node-v$version-linux-$nodearch.tar.xz" node.txz "$sha"
    tar xJf node.txz --strip-components=2 -C "$bin" "node-v$version-linux-$nodearch/bin/node"
    read -r version sha < <(pinned tusd "$arch")
    fetch "https://github.com/tus/tusd/releases/download/v$version/tusd_linux_$goarch.tar.gz" tusd.tgz "$sha"
    tar xzf tusd.tgz --strip-components=1 -C "$bin" "tusd_linux_$goarch/tusd"
    read -r version sha goversion < <(pinned go-camo "$arch")
    fetch "https://github.com/cactus/go-camo/releases/download/v$version/go-camo-$version.go$goversion.linux-$goarch.tar.gz" camo.tgz "$sha"
    tar xzf camo.tgz --strip-components=2 -C "$bin" "go-camo-$version/bin/go-camo"
    # Smokescreen comes as source only. The compiler is not kept.
    read -r version sha < <(pinned golang "$arch")
    fetch "https://go.dev/dl/go$version.linux-$goarch.tar.gz" go.tgz "$sha"
    tar xzf go.tgz
    read -r version sha < <(pinned smokescreen-src "$arch")
    fetch "https://github.com/stripe/smokescreen/archive/$version.tar.gz" smokescreen.tgz "$sha"
    mkdir smokescreen
    tar xzf smokescreen.tgz --strip-components=1 -C smokescreen
    (cd smokescreen && GOTOOLCHAIN=local GOFLAGS=-modcacherw GOCACHE=$work/cache GOPATH=$work/gopath \
        nice "$work/go/bin/go" build -o "$bin/smokescreen" .)
}

# Zulip only takes files from an S3 storage with https and on the default port. Ours may be reached without TLS, inside a
# VPN. If a new release says it differently, this stops the deploy while the old one still runs.
allow_s3_endpoint() {
    rewrite zerver/views/upload.py 'assert url.startswith("https://")' \
        'assert url.startswith(settings.S3_ENDPOINT_URL or "https://")'
    rewrite zerver/views/upload.py 'escaped_path_parts = parsed_url.hostname + quote(' \
        'escaped_path_parts = parsed_url.netloc + quote('
    # shellcheck disable=SC2016
    rewrite puppet/zulip/files/nginx/zulip-include-frontend/uploads-internal.conf \
        'set $download_url https://' 'set $download_url $s3_scheme://'
}

# Replaces a text that is there exactly once, or was replaced before.
rewrite() {
    local file=$1 old=$2 new=$3 text rest
    text=$(cat "$file" && echo .)
    [[ $text != *"$new"* ]] || return 0
    rest=${text#*"$old"}
    [[ $text == *"$old"* && $rest != *"$old"* ]] || die "$file is not as expected: '$old' (see allow_s3_endpoint)"
    text=${text%%"$old"*}$new$rest
    printf '%s' "${text%.}" > "$file.new"
    mv "$file.new" "$file"
}

# What is not from the release: the server for Django, instead of uWSGI, and the lines above. Runs as zulip in the
# release.
install_server() {
    allow_s3_endpoint
    uv pip install -q --python .venv/bin/python --no-deps --require-hashes -r $LIB/gunicorn-requirements.txt
    .venv/bin/gunicorn --version
}

# Runs as zulip, called by prepare. Zulip reads the time of the deployment from the name of its directory, so that is
# what the directory is called; the version is a link to it.
build() {
    local version=$1 sha=$2 dir work
    dir=$RELEASES/$(date -u +%Y-%m-%d-%H-%M-%S)
    work=$(mktemp -d "$RELEASES/.build.XXXXXX")
    # shellcheck disable=SC2064
    trap "rm -rf '$work'" EXIT
    log "download $version"
    curl -fsSL --proto '=https' --retry 3 -o "$work/zulip.tgz" \
        "https://download.zulip.com/server/zulip-server-$version.tar.gz"
    echo "$sha  $work/zulip.tgz" | sha256sum -c --quiet || die "the checksum of $version is wrong"
    # The environment has absolute paths, so it is built where it stays.
    mkdir "$dir"
    tar xzf "$work/zulip.tgz" --strip-components=1 -C "$dir"
    [ "$(sed -n 's/^ZULIP_VERSION = "\(.*\)"$/\1/p' "$dir/version.py")" = "$version" ] || die "not Zulip $version"
    log "tools"
    install_tools "$dir" "$work"
    log "Python environment"
    cd "$dir"
    export PATH=$dir/.ops-deploy/bin:$PATH UV_NO_PROGRESS=1
    nice uv sync --frozen --no-managed-python --only-group=prod -q
    install_server
    ln -s /etc/zulip/settings.py zproject/prod_settings.py
    echo "$sha" > .ops-deploy/ready
    ln -s "$(basename "$dir")" "$RELEASES/$version"
}

# A release may have been built with an older server than the units expect. Does nothing if it fits.
update_server() { as_zulip "$RELEASES/$1" /bin/bash "$0" install-server "$1" >/dev/null; }

# Everything that neither `current` nor `last` nor a prepared version leads to.
clean() {
    local entry keep=" "
    for entry in "$RELEASES"/*; do
        [ ! -L "$entry" ] || keep+="$(readlink -f "$entry") "
    done
    for entry in "$RELEASES"/*/ "$RELEASES"/.build.*; do
        entry=${entry%/}
        [ -L "$entry" ] || [ ! -e "$entry" ] || [[ $keep == *" $entry "* ]] || rm -rf "$entry"
    done
}

prepare() {
    local version=$1 sha=$2 dir=$RELEASES/$1
    check_version "$version"
    [[ $sha =~ ^[0-9a-f]{64}$ ]] || die "not a SHA-256"
    if [ "$(cat "$dir/.ops-deploy/ready" 2>/dev/null)" = "$sha" ]; then
        log "$version is ready"
        return
    fi
    [ "$(linked current)" != "$version" ] || die "$version is running, but was not built from this checksum"
    rm -f "$dir"
    clean
    as_zulip "$dir" /bin/bash "$0" build "$version" "$sha"
    log "$version is ready"
}

# nginx finds this directory in place of /etc/nginx. The routes are the release's own, only what ops-deploy
# has to say differently (/etc/zulip/nginx) replaces them.
build_nginx() {
    local files=$1/puppet/zulip/files/nginx new=$HOME_DIR/nginx.new
    rm -rf "$new"
    mkdir -p "$new/zulip-include/app.d"
    cp /etc/nginx/mime.types "$new/"
    cp "$files"/zulip-include-common/* "$new/zulip-include/"
    cp "$files"/zulip-include-frontend/{api_5xx.json,app,uploads.types} "$new/zulip-include/"
    cp "$files"/zulip-include-app.d/{camo,keepalive-loadbalancer}.conf \
        "$files"/zulip-include-frontend/uploads-internal.conf "$new/zulip-include/app.d/"
    cp -rT /etc/zulip/nginx "$new"
    chmod -R a+rX "$new"
    mkdir -p $HOME_DIR/nginx
    rsync -a --delete "$new/" $HOME_DIR/nginx/
    rm -rf "$new"
}

# While `stopped` is there, nothing that uses the database starts, not even after a reboot (service.j2).
stop_all() {
    touch $STATE/stopped
    systemctl stop zulip.target 'zulip-*'
}

start_all() {
    rm -f $STATE/stopped
    systemctl start zulip.target
    local port until=$((SECONDS + 180))
    port=$(sed -n 's/^nginx_listen_port = //p' /etc/zulip/zulip.conf)
    while [ $SECONDS -lt $until ]; do
        if curl -fsS -m 5 -o /dev/null "http://127.0.0.1:$port/health" 2>/dev/null; then
            log "healthy"
            return
        fi
        sleep 1
    done
    die "started, but /health does not answer: journalctl -u 'zulip-*'"
}

# What the management commands need. They get their current configuration, because all of it was stopped.
start_helpers() { systemctl start zulip-redis.service zulip-memcached.service zulip-rabbitmq.service; }

activate() {
    local version=$1 dir=$RELEASES/$1
    # Added to what is there: a browser may still run the pages of the release before.
    as_zulip "$dir" cp -rT "$dir/prod-static/serve" $HOME_DIR/prod-static
    build_nginx "$dir"
    point current "$version"
}

migrate() {
    log "migrate"
    if ! as_zulip "$1" .venv/bin/python manage.py migrate --noinput --skip-checks >"$STATE/migrate.log" 2>&1; then
        tail -n 20 "$STATE/migrate.log" >&2
        return 1
    fi
    as_zulip "$1" .venv/bin/python manage.py createcachetable third_party_api_results
}

switch() {
    local version=$1 dir=$RELEASES/$1 old dump=$STATE/before-$1.dump unfinished
    check_version "$version"
    [ -s "$dir/.ops-deploy/ready" ] || die "$version is not prepared"
    old=$(linked current)
    unfinished=$(cat $STATE/switching 2>/dev/null || true)
    # Its dump is the only one from before the migration, so nothing else may come in between.
    [ -z "$unfinished" ] || [ "$unfinished" = "$version" ] \
        || die "the switch to $unfinished broke off: deploy $unfinished again, or first go back (zulip-release status)"
    check_complete
    update_server "$version"
    create_database
    # Until `switching` is there, the database is the one of the old release and that one can simply start again.
    if [ -z "$unfinished" ]; then
        trap 'log "nothing changed yet"; [ -z "$(linked current)" ] || start_all' EXIT
    fi
    stop_all
    start_helpers
    cd "$dir"
    if [ -n "$unfinished" ]; then
        log "the last switch to $version broke off; its dump stays"
    else
        if has_tables; then
            log "dump the database"
            (umask 077 && as_postgres pg_dump --format=custom zulip > "$dump.new")
            mv "$dump.new" "$dump"
        fi
        echo "$version" > $STATE/switching
        trap - EXIT
    fi
    migrate "$dir" || die "the migration failed and Zulip is stopped; the way back: zulip-release back ${old:-<version>}"
    [ -z "$old" ] || [ "$old" = "$version" ] || point last "$old"
    activate "$version"
    start_all
    rm -f $STATE/switching
    # The running release, the one before and the dump between them stay.
    local entry name
    for entry in "$RELEASES"/[0-9]*.[0-9]*; do
        name=$(basename "$entry")
        [ "$name" = "$version" ] || [ "$name" = "$(linked last)" ] || rm -f "$entry"
    done
    clean
    for entry in $STATE/before-*.dump; do
        [ "$entry" = "$dump" ] || rm -f "$entry"
    done
    log "$version is running"
}

# Before anything stops: a file that is no dump of Zulip must not cost more than a message.
check_dump() {
    [ -s "$1" ] || die "no dump: $1"
    as_postgres pg_restore --list < "$1" | grep 'TABLE DATA zulip zerver_message ' >/dev/null \
        || die "$1 is not a dump of Zulip's database (pg_dump -Fc)"
}

# From the rename until the new database is complete, only `back` or `restore` may go on, each from the start.
check_complete() {
    [ ! -e $STATE/incomplete ] || die "the database is incomplete, because 'back' or 'restore' broke off: run it again"
}

# Zulip has to be stopped. The database that is there now is only renamed. The caller removes `incomplete`.
replace_database() {
    local dump=$1 kept
    echo "$2" > $STATE/incomplete
    kept=zulip_until_$(date -u +%Y%m%d_%H%M%S)
    if [ "$(sql -d postgres -c "select 1 from pg_database where datname = 'zulip'")" = 1 ]; then
        sql -d postgres -c "select pg_terminate_backend(pid) from pg_stat_activity where datname = 'zulip'" >/dev/null
        sql -d postgres -c "alter database zulip rename to $kept"
        log "the database until now is kept as $kept; delete it later with: runuser -u postgres -- dropdb $kept"
    fi
    create_database
    as_postgres pg_restore --exit-on-error -d zulip < "$dump"
}

back() {
    local want=$1 current failed
    check_version "$want"
    current=$(linked current)
    failed=$(cat $STATE/switching 2>/dev/null || true)
    if [ -z "$failed" ] && [ "$want" = "$current" ]; then
        # Nothing to undo, for example when a switch broke off before it changed anything. Or all of it was done
        # but the last step: `current` is only set when the database is back.
        [ "$(cat $STATE/incomplete 2>/dev/null)" != "back $want" ] || rm $STATE/incomplete
        check_complete
        start_all
        return
    fi
    # A broken switch may or may not have got as far as starting the new release.
    [ -n "$failed" ] || failed=$current
    [ "$want" != "$failed" ] && { [ "$want" = "$current" ] || [ "$want" = "$(linked last)" ]; } \
        && [ -s "$RELEASES/$want/.ops-deploy/ready" ] || die "there is no way back to $want: see 'zulip-release status'"
    check_dump "$STATE/before-$failed.dump"
    update_server "$want"
    stop_all
    replace_database "$STATE/before-$failed.dump" "back $want"
    activate "$want"
    # Only now database and release fit together again.
    rm $STATE/incomplete
    rm -f $STATE/switching
    start_all
    log "$want is running again; pin it in the deploy, or the next one switches to $failed again"
}

restore() {
    local dump
    dump=$(readlink -f "$1")
    check_dump "$dump"
    [ ! -e $STATE/switching ] || die "a switch broke off; finish it or go back first"
    stop_all
    start_helpers
    replace_database "$dump" restore
    cd "$RELEASES/current"
    migrate "$RELEASES/current" \
        || die "this dump does not fit $(linked current). Zulip is stopped until 'restore' gets one that does"
    rm $STATE/incomplete
    start_all
}

manage() {
    cd "$RELEASES/current"
    as_zulip "$RELEASES/current" env "${settings[@]}" .venv/bin/python manage.py "$@"
}

invite() {
    [[ $1 =~ ^[A-Za-z0-9._+-]+@[A-Za-z0-9.-]+$ ]] || die "not a mail address: $1"
    # The link is the only output, so that a caller can use it.
    local settings=("ZULIP_INVITE=$1")
    manage shell --no-imports < $LIB/invite.py
}

# Called by the deploy: the organisation, and its owner if there is no account yet.
bootstrap() {
    local settings=("ZULIP_BOOTSTRAP=$1")
    manage shell --no-imports < $LIB/bootstrap.py
}

status() {
    echo "current $(linked current)"
    echo "last $(linked last)"
    [ ! -e $STATE/switching ] || echo "broken off: switch to $(cat $STATE/switching)"
    [ ! -e $STATE/incomplete ] || echo "database incomplete: run 'back' or 'restore' again"
    [ ! -e $STATE/stopped ] || echo "stopped: starts again after a complete switch, back or restore"
    ls -l $STATE
    sql -d postgres -c "select datname || ' ' || pg_size_pretty(pg_database_size(oid)) from pg_database where datname like 'zulip%'"
}

command=${1:-}
[ "$command" = build ] && { build "$2" "$3"; exit; }
[ "$command" = install-server ] && { cd "$RELEASES/$2"; install_server; exit; }
[ "$(id -u)" = 0 ] || die "run as root"
settings=()
[ "$command" = manage ] && [ $# -gt 1 ] && { manage "${@:2}"; exit; }
exec 9>/run/lock/zulip-release.lock
flock -n 9 || die "another run is active"
case "$command:$#" in
    prepare:3) prepare "$2" "$3" ;;
    switch:2) switch "$2" ;;
    back:2) back "$2" ;;
    restore:2) restore "$2" ;;
    refresh:1)
        check_complete
        [ ! -e $STATE/stopped ] || die "Zulip is stopped because a switch broke off; see 'zulip-release status'"
        update_server current
        build_nginx "$RELEASES/current"
        ;;
    invite:2) invite "$2" ;;
    bootstrap:2) bootstrap "$2" ;;
    status:1) status ;;
    *) sed -n '4,10s/^# *//p' "$0" >&2; exit 2 ;;
esac
