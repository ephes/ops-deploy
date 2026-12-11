write_checksum_manifest() (
    set -euo pipefail
    cd -- "$1"
    # Stage on the same filesystem for atomic publication. Prune only this
    # private directory so similarly named payload files are still covered.
    stage=$(mktemp -d ./.manifest.XXXXXXXX)
    trap 'rm -f -- "$stage/manifest.sha256"; rmdir -- "$stage"' EXIT
    find . -path "$stage" -prune -o -type f ! -path ./manifest.sha256 -print0 |
        sort -z | xargs -0 -r sha256sum >"$stage/manifest.sha256"
    mv -f -- "$stage/manifest.sha256" .
)
