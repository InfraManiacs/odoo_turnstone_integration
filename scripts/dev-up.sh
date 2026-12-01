#!/usr/bin/env bash
#
# Bring up the PERSISTENT local development stack: Postgres + Odoo + the mock
# Turnstone server, with seeded logins and seeded chats, and print what you need
# to start clicking.
#
#   scripts/dev-up.sh              # up, installing/seeding only what is missing
#   scripts/dev-up.sh --reseed     # rebuild the six seeded chats from scratch
#   scripts/dev-up.sh --update     # re-load the addon (-u turnstone_integration)
#   scripts/dev-up.sh --fresh      # `dev-down.sh --purge` first, then build it
#   scripts/dev-up.sh --port N     # publish Odoo on N (default 8169, or the first
#                                  #   free port from 8069 up if N is taken)
#   scripts/dev-up.sh --status     # what is running, without changing anything
#   scripts/dev-up.sh --help
#
# Unlike scripts/test-odoo.sh, this stack is built to STAY:
#
#   * the compose project name is a constant, `oti_dev`, so every run resolves
#     to the same containers, the same volumes and the same database. Nothing
#     here ever calls `down -v`;
#   * the database lives in the volume `oti_dev_db-data`, which
#     scripts/dev-down.sh keeps unless asked to purge;
#   * the six seeded chats are re-pointed at the mock on every `up`, because the
#     mock holds state in memory and comes back empty after a restart.
#
# It also never touches a compose project it did not create. If Docker's
# address pools are exhausted (the known host-wide issue on this machine — see
# how-to/local-dev-environment.md), this script pre-creates ONLY its own network
# with an explicit subnet and compose's own labels, and does not prune anything.
#
# Environment (all optional; each has a printed default):
#   OTI_DEV_ODOO_PORT         host port for Odoo            (8169)
#   OTI_DEV_LONGPOLL_PORT     host port for longpolling    (8172)
#   OTI_DEV_MOCK_PORT         host port for the mock       (8199)
#   OTI_DEV_DB                database name               (turnstone_dev)
#   OTI_DEV_ODOO_IMAGE        default odoo:19.0-20260926
#   OTI_DEV_ADMIN_LOGIN       admin login                 (oti-admin / admin)
#   OTI_DEV_USER_LOGIN        ordinary login              (oti-user / user)
#   OTI_DEV_MOCK_TOKEN        bearer token for the mock   (dev-local-mock-token)
#   OTI_DEV_WAIT_TIMEOUT      seconds to wait for health  (180)
#
# Written for bash 3.2 (macOS /bin/bash): no associative arrays, no ${x,,}.

set -euo pipefail

repo_root=$(cd -- "$(dirname -- "$0")/.." && pwd)
compose_file="$repo_root/docker-compose.dev.yml"
seed_file="$repo_root/scripts/dev-seed.py"

# The stable name, in one place. It is also pinned in docker-compose.dev.yml as
# a literal `name:`; both have to agree or the volumes split in two.
project=oti_dev
odoo_image=${OTI_DEV_ODOO_IMAGE:-odoo:19.0-20260926}
database=${OTI_DEV_DB:-turnstone_dev}
mock_token=${OTI_DEV_MOCK_TOKEN:-dev-local-mock-token}
admin_login=${OTI_DEV_ADMIN_LOGIN:-oti-admin}
admin_password=${OTI_DEV_ADMIN_PASSWORD:-admin}
user_login=${OTI_DEV_USER_LOGIN:-oti-user}
user_password=${OTI_DEV_USER_PASSWORD:-user}
wait_timeout=${OTI_DEV_WAIT_TIMEOUT:-180}
mock_url=http://mock-turnstone:8099

# The volume this project owns. Hard-coded rather than derived so the guard
# below compares like with like: a name computed from the project cannot
# disagree with what compose creates, and a typo would show up as "missing".
db_volume=${project}_db-data

usage() {
    sed -n '2,42p' "$0" | sed 's/^# *//'
}

reseed=0
update=0
fresh=0
status_only=0
port_arg=""
while [ $# -gt 0 ]; do
    case "$1" in
        --reseed) reseed=1; shift ;;
        --update) update=1; shift ;;
        --fresh) fresh=1; shift ;;
        --status) status_only=1; shift ;;
        --port) port_arg=${2:-}; shift 2 ;;
        --port=*) port_arg=${1#--port=}; shift ;;
        -h|--help) usage; exit 0 ;;
        *) echo "dev-up: unknown option '$1' (try --help)" >&2; exit 2 ;;
    esac
done

command -v docker >/dev/null 2>&1 || { echo "dev-up: docker is not on PATH" >&2; exit 2; }
docker compose version >/dev/null 2>&1 || { echo "dev-up: 'docker compose' (v2) is required" >&2; exit 2; }
[ -f "$compose_file" ] || { echo "dev-up: $compose_file is missing; run this from a checkout." >&2; exit 2; }
[ -f "$seed_file" ] || { echo "dev-up: $seed_file is missing; run this from a checkout." >&2; exit 2; }

# ---------------------------------------------------------------------------
# Ports. Two questions, in this order:
#
#  1. Is this project ALREADY publishing one? Then reuse it. Re-running
#     `dev-up.sh` on a live stack has to print the same URL, and the naive
#     "pick a free port" loop does not: the stack's own containers are holding
#     the very ports the loop tests, so every `up` would drift to a new port and
#     every printed URL (and every bookmark) would go stale.
#  2. Otherwise take the requested one, or the first free one from a base. The
#     base is offset from 8069/8072 (docker-compose.yml) and 8069 (other
#     tickets' stacks) because this machine routinely has a dozen Odoo stacks
#     running; scan order matters less than not colliding.
# ---------------------------------------------------------------------------
compose() {
    OTI_DEV_ODOO_PORT="${odoo_port:-0}" \
    OTI_DEV_LONGPOLL_PORT="${longpoll_port:-0}" \
    OTI_DEV_MOCK_PORT="${mock_port:-0}" \
    OTI_DEV_MOCK_TOKEN="$mock_token" \
    OTI_DEV_DB="$database" \
    OTI_DEV_ODOO_IMAGE="$odoo_image" \
        docker compose -p "$project" -f "$compose_file" "$@"
}

own_port() {
    # The host port this project's $1 service already publishes for container
    # port $2, or empty. `compose port` reads the running container, so this is
    # "what is actually in use", not "what the file would ask for".
    compose port "$1" "$2" 2>/dev/null | sed -n 's/.*:\([0-9][0-9]*\)$/\1/p' | head -1
}

port_in_use() {
    port=$1
    if command -v lsof >/dev/null 2>&1; then
        lsof -nP -iTCP:"$port" -sTCP:LISTEN >/dev/null 2>&1
        return $?
    fi
    (exec 3<>/dev/tcp/127.0.0.1/"$port") >/dev/null 2>&1
}

first_free_port() {
    candidate=$1
    limit=$(($1 + 40))
    while [ "$candidate" -lt "$limit" ]; do
        if ! port_in_use "$candidate"; then
            echo "$candidate"
            return 0
        fi
        candidate=$((candidate + 1))
    done
    return 1
}

# `|| true` on every probe: under `set -e` a command substitution whose
# command exits non-zero would abort the script, and "this container is not
# running" is a normal answer, not an error.
#
# Three variables per port: the value, whether it came from an explicit request
# (`pinned`), and whether it came from our own running container (`held`).
# Pinned-by-request ports are not probed — the user asked for that number; a
# held port is in use by the very container we are about to reuse.

odoo_port=""
longpoll_port=""
mock_port=""
odoo_held=0
longpoll_held=0
mock_held=0

odoo_port=$(own_port odoo 8069) || true
longpoll_port=$(own_port odoo 8072) || true
mock_port=$(own_port mock-turnstone 8099) || true
[ -n "${odoo_port:-}" ] && odoo_held=1
[ -n "${longpoll_port:-}" ] && longpoll_held=1
[ -n "${mock_port:-}" ] && mock_held=1

if [ -n "$port_arg" ]; then
    case "$port_arg" in
        ''|*[!0-9]*) echo "dev-up: --port needs a number" >&2; exit 2 ;;
    esac
    odoo_port=$port_arg
    odoo_held=1
fi

[ -n "${odoo_port:-}" ] || odoo_port=${OTI_DEV_ODOO_PORT:-$(first_free_port 8169 || true)}
[ -n "${longpoll_port:-}" ] || longpoll_port=${OTI_DEV_LONGPOLL_PORT:-$(first_free_port 8172 || true)}
[ -n "${mock_port:-}" ] || mock_port=${OTI_DEV_MOCK_PORT:-$(first_free_port 8199 || true)}

# The collision check. `first_free_port` already skipped anything listening, so
# this only fires on a port the caller asked for (a variable or --port) — and it
# must not fire on a port this project already holds, which is not a conflict
# with anybody.
check_port() {
    label=$1
    value=$2
    held=$3
    if [ -z "$value" ]; then
        echo "dev-up: could not find a free $label port; pass OTI_DEV_$(echo "$label" | tr 'a-z-' 'A-Z_')_PORT=<port>." >&2
        exit 2
    fi
    if [ "$held" = 1 ]; then
        return 0
    fi
    if port_in_use "$value"; then
        echo "dev-up: $label port $value is already in use by something else." >&2
        echo "dev-up: pass a free one with --port (Odoo) or the matching OTI_DEV_*_PORT variable." >&2
        exit 2
    fi
}

check_port Odoo "$odoo_port" "$odoo_held"
check_port longpolling "$longpoll_port" "$longpoll_held"
check_port mock "$mock_port" "$mock_held"

url="http://localhost:${odoo_port}"

# ---------------------------------------------------------------------------
# --status: read-only. Answers "is it up, and where" without starting anything.
# ---------------------------------------------------------------------------
if [ "$status_only" = 1 ]; then
    echo "dev-up: project $project"
    if docker volume inspect "$db_volume" >/dev/null 2>&1; then
        echo "dev-up: database volume $db_volume exists (data is kept across restarts)"
    else
        echo "dev-up: database volume $db_volume does not exist yet — run scripts/dev-up.sh"
    fi
    compose ps || true
    if curl -fsS -o /dev/null --max-time 3 "$url/web/login" 2>/dev/null; then
        echo "dev-up: Odoo answers at $url"
    else
        echo "dev-up: nothing answering at $url (try scripts/dev-up.sh)"
    fi
    exit 0
fi

# ---------------------------------------------------------------------------
# Never adopt somebody else's network, and never widen this project's reach.
#
# The known host-wide condition on this machine: Docker's default address pools
# can be fully subnetted while a dozen other projects are up, and
# `docker compose up` then fails with "all predefined address pools have been
# fully subnetted". The workaround from the KB — pre-create ONLY our own network
# with an explicit subnet and the labels compose expects — is applied below, and
# nothing is pruned, removed or restarted that this script did not create.
# ---------------------------------------------------------------------------
network_name="${project}_default"
subnet_in_use() {
    docker network ls --format '{{.Name}}' | while read -r n; do
        subnets=$(docker network inspect "$n" --format '{{range .IPAM.Config}}{{.Subnet}} {{end}}' 2>/dev/null)
        case " $subnets " in
            *" $1 "*) echo "$n"; break ;;
        esac
    done
}

precreate_network_if_needed() {
    if docker network inspect "$network_name" >/dev/null 2>&1; then
        return 0   # already ours (or compose will reconcile it)
    fi
    # Probe the beak: only Docker's own pools being exhausted needs the workaround,
    # so try a throwaway network first and delete only that one.
    probe="oti_dev_probe_$$"
    if docker network create "$probe" >/dev/null 2>&1; then
        docker network rm "$probe" >/dev/null 2>&1 || true
        return 0
    fi
    echo "dev-up: Docker's address pools look exhausted — pre-creating only this project's network"
    # 10.42.x is the range previous tickets used; skip anything already held.
    for octet in 87 88 89 90 91 92 93 94; do
        subnet="10.42.${octet}.0/24"
        if [ -z "$(subnet_in_use "$subnet")" ]; then
            docker network create \
                --subnet "$subnet" \
                --label "com.docker.compose.project=$project" \
                --label com.docker.compose.network=default \
                --label "com.docker.compose.version=$(docker compose version --short)" \
                "$network_name"
            echo "dev-up: created $network_name on $subnet (this project only; nothing was pruned)"
            return 0
        fi
    done
    echo "dev-up: every candidate subnet is taken too; not touching other projects' networks." >&2
    echo "dev-up: free some address space (docker network ls) or ask about the host-wide fix." >&2
    exit 1
}

precreate_network_if_needed

# ---------------------------------------------------------------------------
# --fresh: purge first, through the down script so the rules live in one place.
# ---------------------------------------------------------------------------
if [ "$fresh" = 1 ]; then
    echo "dev-up: --fresh: purging the existing stack and database first"
    "$repo_root/scripts/dev-down.sh" --purge
fi

echo "dev-up: project  $project (stable — this is the same database every run)"
echo "dev-up: database $database in volume $db_volume"
echo "dev-up: image    $odoo_image"

# ---------------------------------------------------------------------------
# 1. Dependencies first: Postgres and the mock, and NOT the Odoo server.
#
#    This ordering is load-bearing. `odoo --database=<name>` CREATES the
#    database when it does not exist and starts installing `base` — from the
#    serving container, in the background, while this script is still deciding
#    whether to run `--init`. Two initialisations of one database race, and the
#    loser is whichever step asks "is the module installed yet" first. So the
#    server is started only after the database has been built, once, by a
#    one-off container whose exit code is the install's result.
# ---------------------------------------------------------------------------
compose up -d --wait --wait-timeout "$wait_timeout" db mock-turnstone

# ---------------------------------------------------------------------------
# 2. Install the addon — on FIRST RUN ONLY. `--init` on an installed module is a
#    no-op, so the check is "is the module row present", asked of the database
#    rather than of a marker file: a marker can be right when the database is
#    not (a restored dump, a volume someone removed by hand).
# ---------------------------------------------------------------------------
module_state() {
    # Empty when the question cannot be answered yet (no database, no base
    # module) — which correctly reads as "not installed" without failing the
    # script on psql's non-zero exit.
    compose exec -T db psql -U odoo -d "$database" -tAc \
        "SELECT state FROM ir_module_module WHERE name = 'turnstone_integration'" \
        2>/dev/null | tr -d '[:space:]' || true
}

# The one-off container that builds or upgrades the database. `run --rm` with
# the service's own mounts means it has the addon and the filestore volume, and
# its exit code is Odoo's, so a module that does not install stops this script
# instead of leaving a stack that half-works.
run_init() {
    compose run --rm --no-deps odoo odoo \
        --config=/etc/odoo/odoo.conf \
        -d "$database" \
        "$@" \
        --stop-after-init \
        --log-level=warn
}

installed=$(module_state)

if [ "$update" = 1 ]; then
    if [ "$installed" != "installed" ]; then
        echo "dev-up: --update: turnstone_integration is '$installed', so installing it instead"
        run_init --init turnstone_integration --without-demo=all
    else
        echo "dev-up: --update: re-loading turnstone_integration (schema/views/assets)"
        run_init -u turnstone_integration
    fi
elif [ "$installed" != "installed" ]; then
    echo "dev-up: first run for this database — installing turnstone_integration (1-2 min)"
    run_init --init turnstone_integration --without-demo=all
else
    echo "dev-up: turnstone_integration already installed — skipping the install"
fi

installed=$(module_state)
if [ "$installed" != "installed" ]; then
    echo "dev-up: FAILED: turnstone_integration is '$installed', not 'installed'." >&2
    echo "dev-up: see: docker compose -p $project -f $compose_file logs" >&2
    exit 1
fi

# ---------------------------------------------------------------------------
# 3. Now start the server, with a database that exists and a module that is
#    installed. `--wait` blocks on its healthcheck, so "up" means answering.
# ---------------------------------------------------------------------------
compose up -d --wait --wait-timeout "$wait_timeout" odoo

# ---------------------------------------------------------------------------
# 4. Seed. `ensure` (the default) creates only what is missing, so this is safe
#    to run on every `up`; `--reseed` rebuilds the six chats.
# ---------------------------------------------------------------------------
seed_mode=ensure
[ "$reseed" = 1 ] && seed_mode=reset

echo "dev-up: seeding ($seed_mode)"
compose exec -T \
    -e OTI_DEV_MOCK_URL="$mock_url" \
    -e OTI_DEV_MOCK_TOKEN="$mock_token" \
    -e OTI_DEV_SEED_MODE="$seed_mode" \
    -e OTI_DEV_ADMIN_LOGIN="$admin_login" \
    -e OTI_DEV_ADMIN_PASSWORD="$admin_password" \
    -e OTI_DEV_USER_LOGIN="$user_login" \
    -e OTI_DEV_USER_PASSWORD="$user_password" \
    odoo odoo shell --config=/etc/odoo/odoo.conf -d "$database" --log-level=warn \
    < "$seed_file" 2>&1 | grep -v '^odoo\.' || true

# The seed prints `seed: OK …` only after it has checked the five cases, and
# exits non-zero on a refusal — but the exit status is lost through the pipe
# above (and `tee`-less pipes do not need it: the grep is the display). Ask the
# database the one question that matters instead, so "seeded" is a fact and not
# a claim about a log line.
seeded=$(compose exec -T db psql -U odoo -d "$database" -tAc \
    "SELECT count(*) FROM turnstone_session WHERE ws_id LIKE 'ws-dev-%'" 2>/dev/null | tr -d '[:space:]' || true)
if [ "${seeded:-0}" -lt 6 ]; then
    echo "dev-up: FAILED: only ${seeded:-0} seeded session(s) are in the database." >&2
    echo "dev-up: re-run with the seed's own output visible:" >&2
    echo "dev-up:   docker compose -p $project -f $compose_file exec -T odoo \\" >&2
    echo "dev-up:     odoo shell --config=/etc/odoo/odoo.conf -d $database < scripts/dev-seed.py" >&2
    exit 1
fi

# ---------------------------------------------------------------------------
# 4. What to do next. Printed last, because it is the only output anyone reads.
# ---------------------------------------------------------------------------
cat <<EOF

  ┌──────────────────────────────────────────────────────────────────────────┐
  │  Turnstone local dev stack is up                                         │
  └──────────────────────────────────────────────────────────────────────────┘

  URL      $url
           (127.0.0.1 only — this stack is not reachable from the network)

  ADMINS   see every session, configure servers, approve tool calls
           login  $admin_login
           pass   $admin_password

  ORDINARY see only their own sessions — the real permission model
           login  $user_login
           pass   $user_password

  Turnstone → Agent Chat is the screen. The seeded chats are:
           Amsterdam patch window          plain exchange         ($admin_login)
           Crash-looping pods + vendor     tool run + linked record ($user_login)
           Q4 invoice reconciliation       WAITING FOR YOUR APPROVAL ($admin_login)
           Overnight deploy triage         20 KB tool output        ($user_login)
           What changed in staging?        empty session           ($admin_login)
           New session (untitled)          the untitled case       ($user_login)

  The mock Turnstone server is at http://localhost:${mock_port} (admin control
  plane: /v1/api/admin/mock/state, token $mock_token).

  RESEED    scripts/dev-up.sh --reseed     rebuild the six chats (owner data kept)
            scripts/dev-up.sh --update     re-load the addon after a schema change
            scripts/dev-up.sh --fresh      wipe the database and start over

  STOP      scripts/dev-down.sh            stop, KEEP the database
            scripts/dev-down.sh --purge    stop and delete the database

  Logs      docker compose -p $project -f docker-compose.dev.yml logs -f odoo
            (run from the repo root, or give -f the file's full path)
  Docs      how-to/local-dev-environment.md

EOF