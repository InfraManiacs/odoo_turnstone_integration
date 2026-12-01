#!/usr/bin/env bash
#
# Stop the local dev stack — and KEEP the database by default.
#
#   scripts/dev-down.sh            # stop the containers, keep every volume
#   scripts/dev-down.sh --purge    # stop AND delete the database + filestore
#   scripts/dev-down.sh --status   # show what is up, change nothing
#   scripts/dev-down.sh --help
#
# The default is the whole reason this script exists next to
# scripts/test-odoo.sh: that one owns a throwaway stack and always ends in
# `down -v`, which is right for a test run and catastrophic for a database the
# owner has been clicking around in. Here, `down` (no `-v`) is the default and
# `--purge` is the deliberate opt-in.
#
# It only ever touches the `oti_dev` compose project, whose volumes are named
# oti_dev_db-data and oti_dev_odoo-data. Another ticket's stack, a test run's
# `oti_test_*` project, or the bare `docker-compose.yml` developer stack above
# it are all out of scope and untouchable from here — there is no global prune,
# no `docker system prune`, and no `docker volume prune` anywhere in this file.

set -euo pipefail

repo_root=$(cd -- "$(dirname -- "$0")/.." && pwd)
compose_file="$repo_root/docker-compose.dev.yml"
project=oti_dev
db_volume=${project}_db-data
odoo_volume=${project}_odoo-data

usage() {
    sed -n '2,20p' "$0" | sed 's/^# *//'
}

purge=0
status_only=0
while [ $# -gt 0 ]; do
    case "$1" in
        --purge) purge=1; shift ;;
        --status) status_only=1; shift ;;
        -h|--help) usage; exit 0 ;;
        *) echo "dev-down: unknown option '$1' (try --help)" >&2; exit 2 ;;
    esac
done

command -v docker >/dev/null 2>&1 || { echo "dev-down: docker is not on PATH" >&2; exit 2; }
[ -f "$compose_file" ] || { echo "dev-down: $compose_file is missing; run this from a checkout." >&2; exit 2; }

# `-p oti_dev` is explicit rather than inferred from the directory: the project
# name is what selects the containers and the volumes, so deriving it from the
# current working directory would make `cd .worktrees/X && dev-down.sh` a
# different stack's teardown. The compose file also pins `name: oti_dev`; both
# agree, and the flag is what makes that independent of cwd.
#
# The environment is supplied so the file can be PARSED: docker-compose.dev.yml
# marks the mock's token as required (`:?`), which is what stops a stack being
# started by hand without one. `down` never starts anything, and the values are
# only ever interpolated into a container definition that is about to be
# removed, so a fixed placeholder here is honest — and it keeps stopping a stack
# from depending on remembering the token it was started with.
compose() {
    OTI_DEV_MOCK_TOKEN="${OTI_DEV_MOCK_TOKEN:-dev-local-mock-token}" \
    OTI_DEV_DB="${OTI_DEV_DB:-turnstone_dev}" \
        docker compose -p "$project" -f "$compose_file" "$@"
}

containers=$(docker ps -aq --filter "label=com.docker.compose.project=$project" 2>/dev/null || true)
volumes=$(
    {
        docker volume ls -q --filter "label=com.docker.compose.project=$project" 2>/dev/null || true
        docker volume inspect "$db_volume" >/dev/null 2>&1 && echo "$db_volume"
        docker volume inspect "$odoo_volume" >/dev/null 2>&1 && echo "$odoo_volume"
    } | sed '/^$/d' | sort -u
)

if [ "$status_only" = 1 ]; then
    echo "dev-down: project $project"
    if [ -z "$containers" ]; then
        echo "dev-down: no containers"
    else
        compose ps || true
    fi
    if [ -z "$volumes" ]; then
        echo "dev-down: no volumes (nothing seeded yet)"
    else
        echo "dev-down: volumes kept across a stop:"
        echo "$volumes" | while read -r v; do echo "  $v"; done
    fi
    exit 0
fi

if [ -z "$containers" ] && [ -z "$volumes" ]; then
    echo "dev-down: nothing to do — project $project is not present on this machine."
    exit 0
fi

if [ "$purge" = 1 ]; then
    echo "dev-down: --purge: removing project $project, its containers AND its volumes"
    echo "dev-down: this deletes the database ($db_volume) and the filestore ($odoo_volume)."
    # `down -v` is scoped to this project name only, so it can reach nothing but
    # the two volumes above. `--remove-orphans` is limited by the same label.
    compose down -v --remove-orphans
else
    echo "dev-down: stopping project $project — volumes and database are KEPT"
    compose down
fi

# Removal is asynchronous enough that an immediate check can race it. Give it a
# few seconds, then report what is actually left rather than what was asked for.
n=0
while [ "$n" -lt 15 ]; do
    containers=$(docker ps -aq --filter "label=com.docker.compose.project=$project" 2>/dev/null || true)
    if [ -z "$containers" ]; then
        break
    fi
    sleep 1
    n=$((n + 1))
done

if [ -n "$containers" ]; then
    echo "dev-down: WARNING: these containers are still present after 15s:" >&2
    echo "$containers" >&2
    exit 1
fi

if [ "$purge" = 1 ]; then
    left=""
    for v in "$db_volume" "$odoo_volume"; do
        if docker volume inspect "$v" >/dev/null 2>&1; then
            left="$left $v"
        fi
    done
    if [ -n "$left" ]; then
        echo "dev-down: WARNING: volumes still present after purge:$left" >&2
        exit 1
    fi
    echo "dev-down: purged — project $project, its database and its filestore are gone."
    echo "dev-down: scripts/dev-up.sh will build and seed a new one from scratch."
else
    echo "dev-down: stopped — the database is still in $db_volume."
    echo "dev-down: scripts/dev-up.sh brings the same data back; --purge deletes it."
fi