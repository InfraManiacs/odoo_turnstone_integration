# The local dev environment — one command up, seeded, database kept

The stack to click around in: Postgres, Odoo 19 and `docker/mock-turnstone`, with the addon
mounted read-write, two known logins, and six seeded conversations. Built for the person testing
the chat UI, not for CI — `scripts/test-odoo.sh` is the other tool and it is deliberately the
opposite (throwaway project, fresh database, `down -v` at the end). Use that one to prove a change
is correct; use this one to look at it.

Everything below was run on 1 Dec 2026 (OTI-5897) against the `release/automation` head. The
commands, ports and seeded counts are this checkout's, not a copy of another doc's.

## The one command

```sh
scripts/dev-up.sh
```

First run pulls `odoo:19.0-20260926` and `postgres:16` if they are not cached, installs the addon
into a new database (`1–2 min`), seeds, and prints the block below. Later runs skip the install
and take about fifteen seconds.

```
  URL      http://localhost:8169

  ADMINS   login  oti-admin    pass  admin
  ORDINARY login  oti-user     pass  user
```

`http://localhost:8169/web/login`, pick database `turnstone_dev`, then **Turnstone → Agent Chat**.
Odoo binds `127.0.0.1` only — this is a laptop stack with a trivial admin password and it must not
be reachable from the network.

Other flags, all verified by running them:

| Command | What it does |
|---|---|
| `scripts/dev-up.sh` | up; install only if the module is missing; seed only what is missing |
| `scripts/dev-up.sh --reseed` | delete the six seeded sessions, empty the mock, rebuild them |
| `scripts/dev-up.sh --update` | `-u turnstone_integration` — after a model, view or asset change |
| `scripts/dev-up.sh --fresh` | `dev-down.sh --purge` first, then build and seed from nothing |
| `scripts/dev-up.sh --status` | what is running and where, changes nothing |
| `scripts/dev-up.sh --port N` | publish Odoo on N instead of 8169 |
| `scripts/dev-down.sh` | **stop and keep the database** |
| `scripts/dev-down.sh --purge` | stop and delete the database and filestore |
| `scripts/dev-down.sh --status` | what is running and which volumes are being kept |

## The worktree trap: this stack is a singleton, and its mount follows whoever ran `up` last

**This actually happened (OTI-5952).** The `oti_dev` container was found mounting
`.worktrees/5950/addons` — another ticket's checkout, five tickets behind — and a browser review
"proved" the composer Stop bar and the Remove control did not exist. They did. The review cost a
full round of false FAILs, and the only visible symptom was a stale-looking UI.

The mechanism, in three facts that each look reasonable:

1. `docker-compose.dev.yml` pins `name: oti_dev`, and `dev-up.sh` passes `-p oti_dev` on top of it.
   The project name is deliberately **not** derived from the directory — that decision is what keeps
   the database, and it is correct.
2. The `odoo` service bind-mounts `./addons`, which compose resolves **relative to the compose
   file's directory** — i.e. to whichever checkout the script was run from.
3. Compose keys container identity on that mount source, so it considers a different source a
   changed service and **recreates** `oti_dev-odoo-1` against it.

Put together: `cd .worktrees/5950 && scripts/dev-up.sh` does not fail, does not warn, and does not
make a second stack. It silently re-points the **one** persistent dev stack at that worktree, and
every later reader — a reviewer's browser, a `curl`, a screenshot — is served that worktree's code.
A restarted container keeps mounting it. `--dev=reload` re-reads the new mount, which makes the
wrong code look freshly deployed.

**`dev-up.sh` now refuses to run from a git worktree.** It detects one two ways — git's own answer
(`--git-dir` vs `--git-common-dir` differ in a linked worktree, and they are equal in the main
checkout) and a path check for `.worktrees/` — and exits 2 with the main checkout spelled out:

```
dev-up: refusing to run from a git worktree.

dev-up:   this checkout   …/odoo_turnstone_integration/.worktrees/5950
dev-up:   main checkout   …/odoo_turnstone_integration
…
dev-up: run it from the main checkout at the repo root instead:
dev-up:     cd …/odoo_turnstone_integration && scripts/dev-up.sh
```

Refusing is the point: the failure mode is not "the stack is slightly off", it is "the stack
confidently shows the wrong revision", and no warning survives being scrolled past. `--status` is
still allowed from a worktree (it changes nothing) and it names the main checkout too.

**This is the one thing `test-odoo.sh` is for.** A worktree that needs its own code running uses the
throwaway stack — its project name comes from a run id (`oti_test_*`), so it cannot collide with
this one or with another ticket's.

### Two habits that catch it anyway

**Every `up` and every `--status` now prints what it is serving**, path and revision, and `--status`
reads the mount back **out of the running container** rather than trusting what the script asked
for:

```
dev-up: serving  …/odoo_turnstone_integration/addons @ 6be5784 (release/automation)
dev-up: mounted  …/odoo_turnstone_integration/addons
```

`<-- NOT this checkout` after `mounted`, or a `WARNING` after the `up`, means the stack is serving
somewhere else — read it before believing a UI. A `+ uncommitted changes in addons/` on the
`serving` line means HEAD does not describe the bytes either, so the SHA is not the whole story.

**A path check is not a content check.** The mount pointing at the right checkout still leaves a
dirty tree, a detached HEAD, or a process running older code. For the full proof — sha256 set-diff
against a `git archive` export, then a behavioural check that cannot be faked by a mount — see
`how-to/proving-which-revision-the-stack-serves.md`. The short version:

```sh
docker inspect oti_dev-odoo-1 --format '{{range .Mounts}}{{.Destination}} <- {{.Source}}{{"\n"}}{{end}}'
docker exec oti_dev-odoo-1 sh -c 'cd /mnt/extra-addons/turnstone_integration && find . -name "*.py" | sort | xargs sha256sum | sha256sum'
```

### If the stack is already re-pointed at the wrong checkout

Run `scripts/dev-up.sh` **from the main checkout**. Compose sees the mount source change, recreates
`oti_dev-odoo-1` against the main `addons/`, and the pinned `oti_dev_db-data` volume means the
database comes back untouched — the seeded chats are still there. Then confirm with `--status`
that `mounted` and `serving` agree. `scripts/dev-down.sh` needs no equivalent guard: it passes
`-p oti_dev` explicitly, only ever runs `down`, and never creates or re-points a mount, so running
it from a worktree cannot move the stack's addons.

## What is in the database

Two logins, created on first seed and re-passworded on every run (they are fixtures; "the printed
login does not work" is the one failure a dev stack must not have):

| Login | Password | Groups |
|---|---|---|
| `oti-admin` | `admin` | Turnstone Administrator, Settings (`base.group_system`) |
| `oti-user` | `user` | Turnstone User + `base.group_user` (the web client) |

The split is the module's real permission model, and the stack proves it live: `oti-admin` sees all
seven sessions, `oti-user` sees exactly the three they own. If a change to the record rules breaks
that, it breaks visibly here rather than in a test.

`base.group_user` on `oti-user` is what makes it an *internal* user, and that is a prerequisite for
seeing the web client at all: without it `/odoo` redirects to `/web/login_successful` and the chat
is unreachable in a browser, while the JSON-RPC routes still answer. It grants no Turnstone
visibility — that is still entirely the record rules, which is why the three-session split above
still holds with it.

**Restart the server after changing it.** `_is_internal()` reads `sudo().has_group('base.group_user')`
from the running process's group cache, so adding the group in the database is invisible to the
server that is already up: `/web/session/authenticate` keeps answering `is_internal_user: false`
until `docker restart oti_dev-odoo-1`. The symptom is a fix that looks like it did not apply.

Six conversations, plus one child workstream, all owned between the two logins:

| `ws_id` | Name in the rail | Owner | What it is for |
|---|---|---|---|
| `ws-dev-1` | Amsterdam patch window | `oti-admin` | a plain two-turn exchange |
| `ws-dev-2` | Crash-looping pods and a new vendor | `oti-user` | a **multi-tool run**: three tool calls, a tool result, and a linked `res.partner` the transcript "created" |
| `ws-dev-3` | Q4 invoice reconciliation | `oti-admin` | **a PENDING APPROVAL**, waiting on a human, with a child workstream (`ws-dev-3-child`) |
| `ws-dev-4` | Overnight deploy triage | `oti-user` | a **long tool output**: 22 KB of log, stored as the 281-char stub the renderer makes |
| `ws-dev-5` | What changed in staging overnight? | `oti-admin` | an **empty** session — a title, no turns |
| `ws-dev-6` | New session | `oti-user` | the **untitled** case: a real conversation still called "New session" |

The rail is deliberately not all one thing: one session is starred, one is pinned into an "Ops"
folder, and one is starred for the ordinary user, so the star, the pin and the folder are all
visible without clicking first.

`ws-dev-6` is the one to look at when working on titles. Turnstone titles a session from its first
turn, and `turnstone_session._detail_vals()` adopts that title into `name` — but only while the row
is still called `"New session"`. `ws-dev-6` is seeded with no `title` at all, so it stays untitled
over a real conversation. That is the defect the title work exists to make visible, kept in the
fixture on purpose.

## Why it is built this way

**The project name is a constant, `oti_dev`, and the volumes are pinned** (`oti_dev_db-data`,
`oti_dev_odoo-data`). Everything about "persistent" follows from that one decision: every run
resolves to the same containers, the same volumes and the same database, and nothing in either
script calls `down -v` except `--purge`. `scripts/test-odoo.sh` derives its project name from a run
id for exactly the opposite reason — so that its `down -v` cannot reach a database anyone cares
about. Do not give this stack a variable project name.

**The install runs BEFORE the server starts.** `odoo --database=<name>` creates the database and
installs `base` when it does not exist. Started as the serving container, that happens in the
background while the script is still deciding whether to run `--init`, and the two initialisations
race — the symptom is `ir_module_module does not exist` from the module check, or a database that
is half-installed. So `dev-up.sh` starts `db` and `mock-turnstone`, builds the database in a
one-off `compose run --rm` container whose exit code is Odoo's, and only then starts `odoo`.

**The module is checked in the database, not in a marker file.** `SELECT state FROM ir_module_module
WHERE name = 'turnstone_integration'`. A marker can be right when the database is not — a restored
dump, or a volume someone removed by hand — and `--init` on an installed module is a silent no-op,
so a wrong answer costs a confusing twenty minutes rather than an error.

**The mock is re-seeded on every `up`, not just on first run.** `docker/mock-turnstone` keeps state
in memory and dies with the process (its README says so: "No persistence. State dies with the
process"). After `dev-down.sh` + `dev-up.sh` the mock comes back empty while the Odoo mirror still
holds six sessions — and the first sync of each would answer 404 and clear its transcript. So
re-seeding the mock is part of bringing the stack up. It is seven in-memory records over HTTP, and
it is the difference between a persistent stack and one that quietly empties itself every morning.

**The sessions are seeded through the addon, not into it.** Each one is built in two halves:

1. the mock gets a workstream with a pinned `ws_id` and a transcript, through its own control plane
   (`POST /v1/api/admin/mock/seed`) — the same helper the test suite uses;
2. Odoo gets its mirror from `turnstone.session.adopt()`, which is the addon's real "attach to a
   workstream that already exists" path. It reads the detail and runs the real `sync_from_server()`
   in the real transaction, so the transcript, the preview, the linked records and the subagent rows
   are built by the real parsers.

Nothing writes `turnstone.message` rows directly and there is no raw SQL anywhere in
`scripts/dev-seed.py`. A seed that inserted rows itself would keep passing after the parser broke;
this one fails, because it goes through the parser.

One consequence worth knowing: `adopt()` is a **manager-only act** for a workstream that is not a
descendant of your own session (`_check_may_adopt` — a transcript carries whatever the agent read).
So the seed adopts every session as `oti-admin` and then reassigns the ordinary user's three, which
is exactly what a scheduled run started outside Odoo looks like. Each is then re-synced as its new
owner, in a **real non-superuser environment** (`api.Environment(cr, user.id, …)`, not
`with_user()`, which keeps `env.su` and would bypass both the record rules and the group checks) —
which is why the "ordinary user sees 3" line is an assertion rather than a hope.

## Ports

Odoo `8169`, longpolling `8172`, mock `8199` — all on `127.0.0.1`. They are offset from the 8069 /
8072 that `docker-compose.yml` uses because this machine routinely has a dozen Odoo stacks up, and
a scan of `docker ps` on the day this was written showed five other `odoo-*` projects plus two other
`turnstone` checkouts.

`dev-up.sh` asks two questions in order: **is this project already publishing a port** (then reuse
it, via `compose port`), and otherwise **the first free one** from the base. The first version only
did the second, which meant a second `dev-up.sh` on a live stack drifted to the next port — the
stack's own containers were holding the very ports the probe was testing. The printed URL then went
stale on every run, and so did any bookmark. If the port you get is not the one you expect, that is
the reason: something else was on 8169.

## The Docker address-pool wall

This machine hits it regularly, and `dev-up.sh` handles it itself:

```
dev-up: Docker's address pools look exhausted — pre-creating only this project's network
dev-up: created oti_dev_default on 10.42.87.0/24 (this project only; nothing was pruned)
```

The condition is host-wide and nothing to do with this repo: with 30-odd networks up, `docker
compose up` fails with `all predefined address pools have been fully subnetted`, and so does a bare
`docker network create`. **Do not prune.** A dozen other tickets' stacks may be live on this box;
`docker network prune` or `docker system prune` can take one of them down mid-run, and the same
applies to removing any project's volumes.

What the script does instead: it creates a throwaway probe network to find out whether the pools
really are exhausted (deleting only that probe), and if they are, pre-creates **only**
`oti_dev_default` on the first free `/24` from `10.42.87.0` up, with the labels compose expects. Its
own `down` removes it, so nothing leaks. See `how-to/gate-pr-chat-ux-wave.md` for the original
incident and the same workaround used by hand for a test run.

## Everyday loops

```sh
# Python changed (controllers, models)
#   --dev=reload picks it up. Nothing to do.

# A model gained a field, or a view/asset changed
scripts/dev-up.sh --update

# The seed itself changed
scripts/dev-up.sh --reseed

# Something is badly wrong and you want a clean database
scripts/dev-up.sh --fresh

# Watch what the user is doing to the mock
docker compose -p oti_dev -f docker-compose.dev.yml logs -f mock-turnstone

# Odoo's log
docker compose -p oti_dev -f docker-compose.dev.yml logs -f odoo
```

The mock's control plane is published on `127.0.0.1:8199`, so it can be poked without going through
Odoo — useful when you want to see what a sync would read:

```sh
T='Authorization: Bearer dev-local-mock-token'; B=http://localhost:8199
curl -s -H "$T" $B/v1/api/admin/mock/state | python3 -m json.tool | head -40
curl -s -H "$T" "$B/v1/api/admin/mock/requests?limit=20"      # what Odoo actually asked for
curl -s -H "$T" $B/v1/api/cluster/ws/ws-dev-3/detail          # one session, as the addon reads it
```

An Odoo shell against the live database, which is where most "why is the rail showing that"
questions get answered:

```sh
docker compose -p oti_dev -f docker-compose.dev.yml exec odoo \
    odoo shell --config=/etc/odoo/odoo.conf -d turnstone_dev
```

`scripts/dev-seed.py` is written to be fed to exactly that command on stdin, so it is also a worked
example of the ORM calls the seed uses.

## Logging in as somebody else

```sh
# Is the ordinary user really restricted?
curl -s -c /tmp/u.jar -X POST http://localhost:8169/web/session/authenticate \
  -H 'Content-Type: application/json' \
  -d '{"jsonrpc":"2.0","params":{"db":"turnstone_dev","login":"oti-user","password":"user"}}'
curl -s -b /tmp/u.jar -X POST http://localhost:8169/turnstone/bootstrap \
  -H 'Content-Type: application/json' -d '{"jsonrpc":"2.0","params":{}}' \
  | python3 -c 'import json,sys; r=json.load(sys.stdin)["result"]; print(r["is_manager"], len(r["sessions"]))'
# False 3
```

Change either password with `OTI_DEV_ADMIN_PASSWORD` / `OTI_DEV_USER_PASSWORD` on the next
`dev-up.sh`, or in Settings → Users after logging in. The seed re-applies its own values on every
run, so a password changed in the UI survives until the next `dev-up.sh` — which is the right
trade: the printed logins keep working.

## Gotchas

- **`OTI_DEV_MOCK_TOKEN` must not change while the database persists.** The seed rewrites
  `turnstone.connection.api_token` on every run, so a changed token is repaired by re-running
  `dev-up.sh` — but a token that differs between the mock container and the database is a 401 on
  every session until you do.
- **`--reseed` deletes only rows whose `ws_id` starts `ws-dev-`.** Sessions the owner started from
  the UI have ids the mock hands out as `ws-00000N` and are never touched. `--fresh` is the
  everything option, and it takes the database with it.
- **`--update` re-loads the module, so it is slower than a plain `up`** (`1–2 min`, and assets
  rebuild). A plain `up` does not touch the schema at all, which is why it is the default.
- **The first `up` after a `--purge` recreates the network too**, so it may pause for a second
  while compose re-subnets. That is the address-pool path above, not a hang.
- **Do not run `scripts/test-odoo.sh` concurrently with a rebuild of this stack** if the pools are
  tight: they are independent projects and the test script will take the next free subnet, but both
  starting at once on a full host is how you get the pool error twice.
- **Never run `scripts/dev-up.sh` from a `.worktrees/<id>` checkout.** It refuses now, but that is
  the trap that cost OTI-5952 a round of false FAILs: the project name is a constant, so an `up`
  from a worktree does not make a second stack — it re-points this one at that worktree's `addons/`.
  See the section above. Use `scripts/test-odoo.sh` for a worktree's code.

## Key files

- `docker-compose.dev.yml` — the stack: `oti_dev`, pinned volumes, `127.0.0.1` ports, `./addons` mount
- `scripts/dev-up.sh` — up, install-if-missing, seed, print; refuses from a worktree; prints what it serves
- `scripts/dev-down.sh` — stop and keep; `--purge` deletes; never touches another project
- `scripts/dev-seed.py` — the two logins and the six conversations, through `adopt()` + `sync_from_server()`
- `docker/mock-turnstone/README.md` — the mock's endpoints and its control plane
- `how-to/proving-which-revision-the-stack-serves.md` — proving which revision is actually live
- `how-to/local-testing.md` — the throwaway test stack, which is the other half of the picture