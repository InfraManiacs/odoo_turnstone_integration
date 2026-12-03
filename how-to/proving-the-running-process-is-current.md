# OTI-5995 environment repair — a stale process is not a stale mount, and how to prove either

Written 3 Dec 2026, from the repair itself. Everything here was observed on the live `oti_dev`
stack, not inferred.

## The two things that were actually wrong

| What | State found | How it was proved |
|---|---|---|
| **Mount / files** | **Current.** `dev-up.sh --status`: `serving …/addons @ 8a0118d (release/automation)`, `addons/` status empty (so the mount is a *commit*, not a dirty tree) | path check + clean `git status -- addons/` |
| **Running Python process** | **25 hours stale.** Started `2026-12-02T22:11:38Z`, i.e. before `2ba11c7`/`b6cd679` (#5970, #5969) merged | behavioural — see below |
| **Mock** | Held all six `ws-dev-*`, but `ws-dev-6` was a **tombstone** (`expired`, 404 on every read) and two views had drifted from the seed spec | `GET /v1/api/admin/mock/state` + a per-session comparison against `build_specs()` |

**The mount was right and the process was wrong.** That is the whole failure mode, and it is the
one a file read cannot see. Two workers before this ticket "proved" the stack current by reading
`/mnt/extra-addons/…` inside the container; both were looking at code the interpreter had never
imported.

## `--dev=reload` did NOT pick the commits up — and the reason is not "no watchdog"

The obvious explanation, and the one this ticket was written with, is that the image has no
watchdog. It does. Check before believing either story:

```sh
docker exec oti_dev-odoo-1 python3 -c "import watchdog; print(watchdog.__file__)"
docker logs oti_dev-odoo-1 2>&1 | grep -E "AutoReload watcher|Watching addons folder"
docker logs oti_dev-odoo-1 2>&1 | grep -c "autoreload: python code updated"
```

Observed:

```
watchdog /usr/lib/python3/dist-packages/watchdog/__init__.py     <- installed
AutoReload watcher running with watchdog                          <- running
Watching addons folder /mnt/extra-addons                          <- watching the right path
0                                                                 <- and it NEVER fired, in 25h
```

`odoo/service/server.py`'s `FSWatcherWatchdog` is real and correctly pointed at
`/mnt/extra-addons`. What never happens is the **event**: on Docker Desktop for macOS the inotify
events of a host bind mount do not cross into the Linux VM's filesystem layer, so `dispatch()`
never runs and `restart()` is never called. `autoreload: python code updated` is the line it would
print — it appears zero times across every addon version bump that landed under that process.

So: on this host `--dev=reload` is inert, whatever `docker-compose.dev.yml` says, and on a Linux
host the same config would work. The reliable trigger is a restart:

```sh
docker restart oti_dev-odoo-1          # odoo only; db + mock + volumes untouched
# or, when the tree itself needs re-reading (module data, views, assets):
scripts/dev-up.sh --update
```

`docker restart` keeps `Created=`, moves `StartedAt` and changes `State.Pid` — that pair is what
distinguishes "a new process" from "the same process, reloaded". Check it:
`docker inspect oti_dev-odoo-1 --format 'Created={{.Created}} StartedAt={{.State.StartedAt}} {{.State.Pid}}'`.

### `--status` reports the mount, not the process

Worth saying plainly because the acceptance criteria of several tickets treat it as a process
check: `dev-up.sh --status` reads `running_mount odoo /mnt/extra-addons` out of the container and
prints `serving <path> @ <sha> (<branch>)`. That is a statement about the bind mount. It was
**correct** throughout this incident, while the process was 25 hours old.

## The content proof: `scripts/check-retry-probe.mjs`

The one behaviour that changed under the stale process, and therefore the one that can tell the
two apart. `TurnstoneClient._request` retries a GET once on a 404 (OTI-5969, `RETRY_ATTEMPTS = 3`,
backoff 0.5 s then 1.5 s); the pre-OTI-5969 client raised `TurnstoneNotFound` on the first one and
`_fetch_detail` recorded `remote_gone`, clearing the transcript.

```sh
node scripts/check-retry-probe.mjs --ws ws-dev-1 --expect-turns 2
node scripts/check-retry-probe.mjs --ws ws-dev-6 --expect-turns 2 --login oti-user --password user
```

It snapshots the workstream out of the mock, expires it, fires **one**
`/turnstone/session/get` with `sync: true` at the running process, and re-seeds the workstream
~5–650 ms after the 404 lands — inside the 500 ms first backoff. The answer is the mock's own
status array for that ws:

```
stale process    detail_get_statuses: [404]          turns 4 -> 0   remote_gone: true
current process  detail_get_statuses: [404, 200]     turns 2 -> 2   remote_gone: false
```

Both were measured on `ws-dev-1`, minutes apart, one `docker restart` between them. `[404, 200]`
cannot be produced by a mount, a branch, `git log`, or a file read: it is the client's retry loop,
in the mock's request log.

`--login` exists because `/turnstone/bootstrap` scopes the rail to the caller's **own** sessions
even for a manager (`_session_list()` adds the owner term deliberately), so `ws-dev-2/4/6` are
invisible to `oti-admin`. Without the flag the probe exits 2 and names the sessions the caller
*can* see.

### The second, independent content proof

The cron `Turnstone: poll launched automation sessions` failed **46 times** with
`AttributeError: 'turnstone.automation.run' object has no attribute '_poll_launched_sessions'`
while `_poll_launched_sessions` sits at `models/turnstone_automation_run.py:864` in the mount —
the exact signature of a process older than its files. After the reload it reads
`fully done (#loop 1; done 0; remaining 0)`. Cheap, and no fixture needed:

```sh
docker logs oti_dev-odoo-1 2>&1 | grep "has no attribute" | tail -1
docker logs -t oti_dev-odoo-1 2>&1 | grep "poll launched" | tail -2
```

Compare the timestamps against `State.StartedAt`. Note `docker logs` spans the **container**, so it
still contains the old process's errors after a restart — the timestamp is what tells you which
process wrote them.

## Re-seeding the mock non-destructively

`scripts/dev-up.sh` runs the seed in `ensure` mode and never destroys a row it did not make.
Two facts that make it safe on a shared host:

- it re-seeds only `ws-dev-*`; another ticket's `ws-00000N` or `oti5xxx-*` workstream is untouched
  (verified: `probe-5974-interactive`, `probe-5974-q2`, `probe-5974-coord2`, `ws-000001` survived);
- `--reseed` is the destructive mode (`POST /admin/mock/reset` + unlink the six), so **never run
  it** on the shared stack to fix drift. `ensure` + `scripts/repair-dev-views.py` is the
  non-destructive path.

The mock's `expired` list is a **tombstone log**, not a row: `ws-dev-6` appearing there means some
earlier run `POST /expire`d it, and an `ensure` seed recreates the workstream but leaves the
tombstone entry. Judge presence from `state.workstreams`, never from `state.expired`.

`model_alias` differences are not drift: `state.create_workstream` defaults it to
`DEFAULT_MODEL_ALIAS` (`state.py:776`), so a spec that omits it and a mock that reports
`mock-model` agree. Compare against the mock's own default, or exclude the key.

## The view does not heal itself, and that is correct

After re-seeding, two sessions kept more view turns than the seed spec because
`turnstone.message._replace_transcript` **refuses** a shorter-non-prefix page and an empty page over
a non-empty mirror. Those refusals are right — they are what a node that has not loaded history
answers, and acting on one deletes a conversation the user came to read (OTI-5729). The stack says
so in `sync_note`:

```
ws-dev-3  "Turnstone returned 2 of 4 stored turns, and not as the beginning of this session's
           transcript — a partial or bounded response. The stored transcript was kept."
ws-dev-5  "Turnstone returned no message history, so the 5 stored turn(s) were kept rather than
           cleared."
```

So a drifted dev stack **cannot** repair itself, and the repair has to be a caller that knows the
remote changed. That is exactly what `authoritative=True` means
(`turnstone_session.sync_from_server`), and it is the flag `action_rewind` already passes.

`scripts/repair-dev-views.py` uses it, for `ws_id LIKE 'ws-dev-%'` only:

```sh
docker compose -p oti_dev -f docker-compose.dev.yml exec -T odoo \
  odoo shell --config=/etc/odoo/odoo.conf -d turnstone_dev \
  < scripts/repair-dev-views.py
```

It touches the **view** (`turnstone.message`) only. `turnstone.turn` is append-only: the turns the
view stops showing get `superseded_at`/`superseded_reason` (`retry` here) and stay readable. On
`ws-dev-1` that is 54 archive rows, 2 live — the 52 superseded rows are the history of every earlier
seed and UI session, which is the archive working as designed, not damage.

**Do not "fix" drift by deleting rows.** The archive's whole durability story rests on a reader
being able to trust that what is in it is what Turnstone said; `write()` and `unlink()` both raise
for everyone, `sudo()` included.

## A criterion that contradicts itself: "4 view turns" vs "back to the seed spec"

The ticket asked for `ws-dev-1` to hold **4** view turns (criterion 3) and for all six to be back
to the **seed spec** (criterion 4). For `ws-dev-1` those disagree, and the seed spec is **2**:

- `scripts/dev-seed.py`'s payload is 2 messages, in every version of the file
  (`git log --all -S'"ws-dev-1"' -- scripts/dev-seed.py` → one commit, `26e661e`, 2 `role`s);
- the extra 2 were `user: "thanks"` + `assistant: "Mock reply: no model was called…"`
  (`MOCK_TURNSTONE_REPLY`) — UI activity, i.e. exactly "leftover turns from earlier UI activity"
  that criterion 4 removes;
- the review driver that will consume this stack asserts 2: `artifacts/oti5973/review-driver.mjs:11`
  "Its Odoo mirror is the seed spec VERBATIM (2 turns)", and `scripts/click-through.mjs:58` calls it
  a "plain 2-turn exchange".

So the "4" was #5973's measurement of the *drifted* state, quoted into the ticket as a finding. Keep
the stack on the seed spec. **A stack left at 4 would fail #5973's own path-A assertions** — the
number in the criterion and the number in the consumer disagreed, and the consumer wins.

The general lesson: when an acceptance criterion names a count, grep the consumer that will assert
it before treating the number as a target.

## Checking it all, in order

```sh
scripts/dev-up.sh --status                                   # serving <sha>, mounted <path>, answers
docker inspect oti_dev-odoo-1 --format \
  'Created={{.Created}} StartedAt={{.State.StartedAt}} {{.State.Pid}}'
docker logs -t oti_dev-odoo-1 2>&1 | grep -c "autoreload: python code updated"   # 0 here = inert
node scripts/check-retry-probe.mjs --ws ws-dev-1 --expect-turns 2                # [404, 200]
docker logs -t oti_dev-odoo-1 2>&1 | grep "attempt .* of 3 failed" | tail -1     # dated AFTER StartedAt
curl -s -H 'Authorization: Bearer dev-local-mock-token' \
  http://localhost:8199/v1/api/admin/mock/state | python3 -m json.tool | head -20
```

## Key files

- `scripts/check-retry-probe.mjs` — the content proof; exit 0 only on `[404, 200]` with the
  transcript intact
- `scripts/repair-dev-views.py` — `authoritative=True` repair of drifted `ws-dev-*` views
- `scripts/dev-up.sh` — `--status` (mount), `--update` (module data/views/assets), `ensure` seeding
- `scripts/dev-seed.py` — the six payloads, and the "6 seeded sessions" check that fails the run
  when a view does not match
- `how-to/proving-which-revision-the-stack-serves.md` — the four-check ladder, of which step 4
  (behavioural) is the only one that sees a stale process
- `how-to/local-dev-environment.md` — the stack itself
- `docker/mock-turnstone/state.py` — `DEFAULT_MODEL_ALIAS`, `rewind()`, and the tombstone log
