# Chat UI inventory — what the product already is, before any more design

**Ticket** OTI-5844 · **Date** 2026-11-30 · **Purpose** the study that has to come before v4.
**Question it answers** the owner's: *"i need each icon or menu option defined … dont invent features
and things instead you are optimizing what we already have."*

Every claim below cites a file and a symbol, and was read from the code on `origin/main`
(`4601388`) at the time of writing. Where something is a **proposal**, it says so and names the
data it would need. Nothing is described as existing that was not found.

> **Base-branch note (read this first).** The `amp-5844` worktree started 62 commits behind
> `origin/main`. On that stale tree `turnstone.session._as_list_item` and `_list_payload` did not
> exist at all, and neither did the closed-session tier or `message_count`. The worktree was
> fast-forwarded to `origin/main` before this inventory was written, so **everything below describes
> `origin/main`**, which is the code a designer will actually build on. Anyone re-running this study
> should confirm `git merge-base --is-ancestor 2ce934d origin/main` first (that is OTI-5742, the
> listing fix, and it is the commit the whole sidebar contract hangs on).

---

## 1. What is on screen today

The chat is one OWL client action, `turnstone_integration.chat`
(`views/turnstone_menus.xml:4-7`, component registered in `static/src/js/turnstone_chat.js:1166`).
It owns the whole content region — it declares **no control panel**, so Odoo's breadcrumb and
search bar are not present (`grep -rn "o_control_panel" static/src/xml/` → 0 hits).

Top-level layout, `static/src/xml/turnstone_chat.xml:5`:

```
div.o_turnstone_chat.d-flex.h-100
├── aside.o_ts_sidebar   (260px fixed, border-end)
└── section.o_ts_main    (flex-grow-1, column)
```

### 1.1 The session rail (`aside.o_ts_sidebar`)

A single fixed-width column, `width:260px; min-width:260px`
(`static/src/scss/turnstone_chat.scss:6-8`). It has **no media queries at all**
(`grep -c "@media" static/src/scss/turnstone_chat.scss` → `0`), so it does not adapt to phone width
today.

| Element | Where | Backing source |
|---|---|---|
| Head: bold span "Sessions" | `.xml:9-11` | hardcoded literal |
| Head: `+` new-session button | `.xml:12-14` → `toggleNewForm()` (`.js:609`) | UI state only |
| **New-session form** — mode pills "Agent" / "Custom" | `.xml:19-24` | `state.mode`, seeded from `state.agents.length` (`.js:263`) |
| · agent card: name, `coord` badge | `.xml:39-51` | `bootstrap.agents[]` `.id .name .kind` |
| · agent card: description | `.xml:52` | `bootstrap.agents[].description` |
| · agent card: skill / persona / model / files row | `.xml:53-58` | `bootstrap.agents[]` `.skill .persona .model .supports_attachments` |
| · "No agents are configured for you yet." | `.xml:35-37` | empty state |
| · Server `<select>` (only when >1) | `.xml:61-69` | `bootstrap.connections[]` `.id .name .is_default` |
| · Name `<input>` | `.xml:71-75` | UI state |
| · Skill `<select>` | `.xml:77-87` → `skillChoices` (`.js:641`) | `catalog.skills[]` `.name .description .kind` |
| · Type `<select>` interactive/coordinator + help text | `.xml:89-105` → `onKindChange()` (`.js:656`) | UI state |
| · Persona `<select>` | `.xml:107-113` → `personaChoices` (`.js:648`) | `catalog.personas[]` `.name .display_name .applies_to_kinds` |
| · Model `<input list=…>` + `<datalist>` | `.xml:115-127` | `catalog.models[]` |
| · "Start" button | `.xml:127` → `createSession()` (`.js:762`) | `POST /turnstone/session/new` |
| · "Attach to a running job" ws-id input + Attach | `.xml:134-147` → `adopt()` (`.js:984`) | `POST /turnstone/session/adopt` |
| · "Find ids under Turnstone → Live Activity." | `.xml:143-145` | `bootstrap.is_manager` |
| **Session list** — empty text "No sessions yet." | `.xml:149-152` | `state.sessions.length` |
| · row: indent by nesting depth | `.xml:155` (`padding-left: 8 + depth*14`) | `sessionTree` getter (`.js:527`) |
| · row: subagent marker `fa-level-up` | `.xml:159-161` | `s.depth` |
| · row: name | `.xml:162` | `s.name` |
| · row: approval `!` badge | `.xml:164-165` | `s.has_pending_approval` |
| · row: state label | `.xml:168` | `s.state` → `stateLabel()` (`.js:1146`) |
| · row: `coord` badge | `.xml:171` | `s.kind` |
| · row: skill | `.xml:170` | `s.skill` |
| · row: **"N msg"** count | `.xml:177-180` | `s.message_count` |
| · row: active highlight | `.xml:155` → `.o_ts_active` | `state.session.id === s.id` |

**That is the entire rail.** There is no search field, no sort control, no filter, no group-by, no
favourite, no context menu, and no pagination ("load more") anywhere in it — confirmed by reading
the template end to end and by `grep -n "search\|filter\|sort" static/src/xml/turnstone_chat.xml`
→ one hit, and it is the class name `input-group` inside the adopt widget.

Every "does not exist" claim in this document was checked with a grep, and three greps returned
non-zero hits that had to be read before the claim was kept. Recording them so the next person does
not have to re-run them: `grep -rn "favourite\|favorite\|is_pin\|star" models/` hits 87 times, **all**
of them the substring inside "starting"/"start" in automation docstrings — there is no favourite
field; `grep -rn "suggest" models/ static/src/` hits 3 times, all `difflib.get_close_matches`
("Did you mean …?") in the automation model — nothing produces suggestion chips; `grep -rin "mic\|
microphone\|voice\|speech" ...` hits 2 times, both the word "dynamic"/a scheduling docstring — there
is no voice input.

Rows arrive newest-first from the server (`_session_list`, `controllers/main.py:116`, which sorts on
`(last_activity, id)` descending at `:175-177`) and are then re-nested client-side by
`get sessionTree()` (`.js:527-558`). The client re-sorts nothing, filters nothing.

### 1.2 The conversation pane (`section.o_ts_main`)

| Element | Where | Backing source |
|---|---|---|
| Loading… | `.xml:191` | `state.loading` |
| Danger alert "Turnstone is not reachable." | `.xml:192-196` | `state.error` |
| Info alert "No Turnstone server configured." | `.xml:198-201` | `state.connections.length` |
| Empty state: `fa-comments` + "Pick a session, or start a new one." | `.xml:202-204` | `!state.session` |
| **Header** — back button (`fa-angle-left` + parent name) | `.xml:213-216` → `goBack()` (`.js:560`) | `backTarget` getter (`.js:569`): `navStack` or `parent_session_id`/`parent_name` |
| · session name (bold) | `.xml:218` | `session.name` |
| · state label · agent · skill · persona · model · tool calls · % context | `.xml:219-235` | `session` `.state .agent_name .skill .persona .model .tool_calls .context_ratio` |
| · `coordinator` badge | `.xml:236-238` | `session.kind` |
| · `attached` badge | `.xml:240-241` | `session.adopted` |
| · **Stop** button (only while `thinking`) | `.xml:242-248` → `cancelGeneration()` (`.js:924`) | `POST /turnstone/session/cancel` |
| · **Retry** button `fa-repeat` (only while `idle`) | `.xml:250-256` → `retry()` (`.js:957`) | `POST /turnstone/session/retry` |
| · **Rewind** button `fa-undo` (only while `idle`) | `.xml:258-266` → `rewind(1)` (`.js:970`) | `POST /turnstone/session/rewind` |
| · **Close** button (always) | `.xml:267-272` → `closeSession()` (`.js:942`) | `POST /turnstone/session/close` |
| **Sync notice** (new, OTI-5791) | `.xml:288-297` | `syncNotice` getter (`.js:1094`): `session.sync_note` / `session.remote_gone`, `fa-plug` or `fa-info-circle` |
| **Thread** — guard notice | `.xml:304-306` | `m.is_guard_notice` + `m.body` |
| · tool result row: caret + `fa-terminal` + one-line summary | `.xml:312-322` → `toolSummary()` (`.js:1063`) | `m.body` (first line, 110 chars) |
| · tool result expanded: `<pre>` | `.xml:323` | `m.body` |
| · tool-call names line (`fa-cog`) | `.xml:329-331` | `m.tool_names` |
| · **bubble**: role label "You"/"Agent" | `.xml:333-336` | `m.role` |
| · bubble: markdown body | `.xml:339` → `renderBody()` (`.js:1045`) | `m.body` via `static/src/js/markdown.js:97` |
| · activity line (`fa-circle-o-notch` spin + text or "Working…") | `.xml:344-352` | `session.state === 'thinking'`, `session.activity` |
| **Approvals** — amber alert "Approval needed", tool name, `<pre>` preview, Approve / Deny | `.xml:354-380` → `resolveApproval()` (`.js:907`) | `session.pending_approvals[]` `.tool .preview`; `POST /turnstone/session/approve` |
| **Subagents** panel — count, hide/show, per child: state badge, name, activity, tool count, open/attach | `.xml:383-417` → `openChild()` (`.js:1006`) | `session.subagents[]` `.state .name .activity .tool_calls .depth .gone .odoo_session_id` |
| **"Records this agent touched"** chips | `.xml:419-429` → `openLinkedRecord()` (`.js:1022`) | `session.linked_records[]` `.operation .name .res_model .res_id` |
| **Attachments** — Attach file input, uploading spinner, chips with kind icon + filename + ×, accepted-types hint | `.xml:432-454` → `onFilesPicked()` (`.js:719`), `removeAttachment()` (`.js:751`) | `session.supports_attachments`; `GET/POST /turnstone/session/attachment*` |
| **Composer** — 2-row textarea, "Enter to send · Shift+Enter…", Send button | `.xml:457-470` → `onKeydown()` (`.js:899`), `send()` (`.js:862`) | UI state; `POST /turnstone/session/send` |

The composer is a **plain textarea above a Send button**, not a pill. There is no `+`, no mic, no
toolbar, no model picker, no suggestion chips.

### 1.3 SCSS — what the styling actually does

`static/src/scss/turnstone_chat.scss` (273 lines) styles exactly the classes above: sidebar width
(`:6-8`), row hover/active (`:11-20`), `.o_ts_bubble` with `max-width:80ch` and a user-vs-agent
background (`:28-40`), markdown element styling scoped under `.o_ts_md` (`:90-160`), tool rows
(`:170-200`), subagent list (`:130-145`, `:186-190`), and the flex rule that keeps the thread the
only shrinking element (`:205-220`). Colours are all `rgba(0,0,0,.0x)` / Bootstrap CSS variables —
there is **no token layer and no `.dark.scss`**, so nothing here would follow a theme change.

### 1.4 The two neighbouring client actions (not the chat, but same app)

- **Live Activity** (`turnstone_integration.live`, `views/turnstone_live_views.xml`) — manager-only
  cluster table: 6 stat tiles (Workstreams / Working / Need approval / Errored / Nodes / Tool calls),
  auto-refresh button, and rows with state badge, activity, model, tool calls, % context, open/attach
  (`static/src/xml/turnstone_live.xml:23-124`). Backed by `POST /turnstone/live`
  (`controllers/main.py:471`).
- **Scheduled Jobs** (`turnstone_integration.schedules`) — read-only list, manager-only,
  `POST /turnstone/schedules` (`controllers/main.py:535`) and `/turnstone/schedule/runs` (`:575`).

Both are the *only* places a user can see cluster-wide activity or schedules. Neither is reachable
from the chat client.

---

## 2. What the payload actually provides

Two serialisers, both on `turnstone.session`. Nothing else builds a sidebar row or a conversation.

### 2.1 Per session row — `_list_payload()` / `_as_list_item()`

`models/turnstone_session.py:1256` computes counts for the whole page in one `_read_group`
(not per row), then `_as_list_item(message_count)` at `:1280` returns exactly **15 keys**
(verified by extracting the dict literal):

| field | type | rendered in the rail? |
|---|---|---|
| `id` | int | used as key and to open (`pickSession`) |
| `name` | Char | yes (`.xml:162`) |
| `state` | Selection | yes, via `stateLabel()` (`.xml:168`) |
| `agent_id` | Many2one→id | **no** — only used by `fallbackSession()` (`.js:391-402`) |
| `agent_name` | Char | **no** in the rail; yes in the conversation header (`.xml:222`) |
| `skill` | Char | yes (`.xml:170`) |
| `kind` | Selection | yes, `coord` badge (`.xml:169`) |
| `ws_id` | Char | **no** — used by `sessionTree` to nest (`:528`) |
| `parent_ws_id` | Char | **no** — used by `sessionTree` to nest (`:533`) |
| `adopted` | Boolean | **no** |
| `has_pending_approval` | Boolean (stored compute) | yes, `!` badge (`.xml:164`) |
| `last_activity` | iso8601 string | **no — never rendered anywhere** |
| `message_count` | int | yes, "N msg" (`.xml:179`) |
| `connection_id` | Many2one→id | **no** in the rail; used by `adopt()` as a default (`.js:1017`) |
| `connection_name` | Char | **no — never rendered anywhere** |

### 2.2 Per conversation — `_as_dict()`

`models/turnstone_session.py:1307` returns **30 top-level keys** (verified by extracting the dict
literal):

**26 scalar keys:** `id`, `ws_id`, `name`, `state`, `skill`, `persona`, `model` (from
`model_alias`), `connection_id`, `connection_name`, `node_id`, `kind`, `parent_ws_id`,
`parent_session_id`, `parent_name`, `adopted`, `agent_id`, `agent_name`, `remote_gone`, `sync_note`,
`supports_attachments`, `activity`, `activity_state`, `tool_calls` (from `tool_call_count`),
`tokens` (from `token_count`), `context_ratio`, `last_activity`.

**4 collections:**

`messages[]` — 5 keys each (`:1355-1363`): `id`, `role`, `body`, `tool_names`,
`is_guard_notice`. **Not** `sequence`, **not any timestamp**.

`subagents[]` — 9 keys each (`:1365-1377`): `ws_id`, `odoo_session_id`, `name`, `state`
(`"done"` when `gone`), `kind`, `activity`, `tool_calls`, `depth`, `gone`.

`linked_records[]` — 5 keys each (`:1378-1388`): `id`, `res_model`, `res_id`, `operation`, `name`.

**Approvals**, flattened by `_flatten_approvals()` (`:1398`), 5 keys each: `cycle_id`, `call_id`,
`tool` (`func_name` or `approval_label`), `preview`, `judge` (judge or heuristic verdict).

### 2.3 Bootstrap — `POST /turnstone/bootstrap`

`controllers/main.py:63-114`. Returns `agents[]` (11 keys incl. `color`), `connections[]`
(`id`, `name`, `is_default`, `default_skill`, `default_persona`), `sessions[]` (the list payload
above), `is_manager`, `poll_interval`, `show_tool_calls`. Also accepts `current_session_id` as the
`include_id` hint (`:96`).

### 2.4 The listing is bounded, and the bounds matter to any design

`_session_list()` (`controllers/main.py:116`):

- **60** open sessions (`state != "closed"`, `:154`);
- **20** closed sessions appended after them (`:155-157`);
- plus the session being opened, if it falls outside both windows (`:163-167`);
- plus subagents of everything listed, 60 cap (`:173-179`);
- then sorted newest-first (`:174-176`).

There is **no offset, no cursor, no `has_more`**. A user with 400 sessions sees at most 80 rows and
has no way to reach row 81 except by opening it by id. This is the single most important constraint
for any "organise a growing pile" design: *the list is a window, not a corpus.*

---

## 3. What exists on the models and is never shown

### 3.1 `turnstone.session`

| field | line | in a payload? | rendered? | note |
|---|---|---|---|---|
| `user_id` ("Owner") | `:85-88` | **no** | no | Record rule `rule_session_own` makes every user's list own-sessions-only, but a **manager sees everyone's** (`rule_session_manager`, `security/turnstone_security.xml:61-66`) and the chat gives no clue whose row is whose. |
| `has_queued_message` | `:130-133` | **no** | no | A message is waiting behind the in-flight turn. Route `POST /turnstone/session/cancel_queued` (`controllers/main.py:427`) exists and `action_cancel_queued` (`:547`) works — **no JS calls it** (`grep -n "cancel_queued" static/src/js/*.js` → 0). A working capability with no way to reach it. |
| `node_id` | `:105` | `_as_dict` only | no | Which Turnstone node hosts the session. |
| `tokens` (`token_count`) | `:135` | `_as_dict` only | no | The conversation header shows `tool_calls` but not tokens. |
| `activity_state` | `:124` | `_as_dict` only | no | `activity` (the text) is rendered; the machine state is not. |
| `subagent_count` | `:143` | **no** | no | Computed; the panel counts `session.subagents.length` client-side instead. |
| `linked_record_count` | `:145` | **no** | no | Same: the strip counts client-side. |
| `last_activity` | `:139` | both | **no** | In *both* payloads and never drawn. This is free "2h ago" that the product already pays for. |
| `connection_name` | via relation | both | **no** | Free "which server" label. |
| `remote_gone` / `sync_note` | `:153-166` | `_as_dict` only | yes, since OTI-5791 | The one "exists but unshown" field that has already been fixed. |
| `pending_approval_json` | `:148` | as `pending_approvals` | yes | |
| **no `active` field** | — | — | — | `grep -c "active = fields" models/turnstone_session.py` → **0**. There is no archive. `action_close` (`:563`) is semantic (it closes the *remote* workstream), not a local tidy. |

### 3.2 `turnstone.message`

`models/turnstone_message.py:14-40`. Fields: `sequence` (`:23`), `role` (`:25`), `body` (`:34`),
`tool_names` (`:37`), `is_guard_notice` (`:38`). **Five columns, and that is all.**

Three consequences a designer must know:

1. **There are no per-message timestamps.** `sequence` is "position in the transcript as Turnstone
   returned it. **Not a timestamp**" (`:21-22`). Turnstone's own detail payload *does* carry a
   `timestamp` (the mock normaliser preserves it, `docker/mock-turnstone/state.py:340-355`) but
   `_render()` (`:70-110`) does not store it. **Any time next to a turn ("11:02") is new data, not
   new styling.**
2. **There is no reasoning / thinking text.** `_render()` skips every `system` row that is not an
   output-guard notice (`:99-101`). Agent reasoning, if Turnstone sends it, is discarded at sync.
3. **Tool bodies are truncated to 280 characters in the mirror** (`:96`). The chat's expanded `<pre>`
   shows at most that. A full command shown in an approval or thinking panel is not available from
   the mirror.

### 3.3 `turnstone.linked.record`

`models/turnstone_linked_record.py:22-40`: `session_id`, `res_model`, `res_id`, `operation`
(create/write/message), `display_name_cache`, `record_exists` (compute). **No timestamp** — so the
"what did this session touch, and when" list cannot be ordered by time today.

---

## 4. What the product already lets a user DO

### 4.1 JSON-RPC routes — `controllers/main.py`

| route | line | convenience | called from the chat JS? |
|---|---|---|---|
| `/turnstone/bootstrap` | `:63` | everything the client needs before acting | yes |
| `/turnstone/catalog` | `:193` | skills/personas/models for the new-session form | yes |
| `/turnstone/session/new` | `:251` | create a session (workstream is lazy, on first send) | yes |
| `/turnstone/session/new_from_agent` | `:286` | create from a saved agent — **the path most users should take** | yes |
| `/turnstone/session/get` | `:359` | open, optionally `sync=true` to poll Turnstone | yes |
| `/turnstone/session/send` | `:369` | send a turn | yes |
| `/turnstone/session/approve` | `:381` | approve/deny (accepts `feedback`) | yes (`feedback` never sent) |
| `/turnstone/session/cancel` | `:390` | stop the in-flight turn | yes |
| `/turnstone/session/close` | `:399` | close the remote workstream, keep the row + transcript | yes |
| `/turnstone/session/retry` | `:409` | re-run the last message | yes |
| `/turnstone/session/rewind` | `:418` | drop N turns | yes (`turns=1` only) |
| `/turnstone/session/cancel_queued` | `:427` | drop a queued message | **no** |
| `/turnstone/session/children` | `:436` | subagents of a session | **no** (client reads `_as_dict().subagents`) |
| `/turnstone/session/adopt` | `:456` | join an existing workstream by `ws_id` | yes |
| `/turnstone/session/attachments` | `:328` | list | yes |
| `/turnstone/session/attachment/add` | `:339` | upload base64 | yes |
| `/turnstone/session/attachment/remove` | `:349` | delete | yes |
| `/turnstone/live` | `:471` | cluster feed — **manager only** | Live Activity action |
| `/turnstone/schedules` | `:535` | schedules — **manager only** | Scheduled Jobs action |
| `/turnstone/schedule/runs` | `:575` | runs of one schedule — **manager only** | Scheduled Jobs action |
| `/turnstone/webhook/<key>` | `:645` | public HTTP POST, automations | external callers |

### 4.2 Model actions — `models/turnstone_session.py`

`action_send` (`:464`), `action_approve` (`:479`), `action_retry` (`:514`), `action_rewind` (`:529`),
`action_cancel_queued` (`:547`), `action_cancel_generation` (`:555`), `action_close` (`:563`),
`action_add_attachment` (`:1071`), `action_remove_attachment` (`:1106`),
`adopt` (`:1172`), `action_open_chat` (`:1412`).

`action_open_chat` (`:1412-1419`) is the deep-link: it returns the client action with
`params: {session_id: id}`, and `onWillStart` honours `props.action.params.session_id`
(`static/src/js/turnstone_chat.js:212`). **Any surface that can produce a session id can link
into the chat today.**

**There is no rename, no delete, no archive, no duplicate, no move, no tag, no favourite, no
create-from-existing-session.** `name` is a plain writable `Char` and the ACL grants users write
(`security/ir.model.access.csv:4`), so an ORM write would work — but nothing calls it, and the chat
header renders the name as a `<span>`, not an input (`.xml:218`).

### 4.3 What the client remembers locally

Not a capability on the server, but the resume machinery, so it belongs in the inventory.
`static/src/js/turnstone_chat.js`:

- `storageKey(uid)` (`:23`) — `turnstone_integration.chat.v1.uid:<id>`; per-user so a shared browser
  does not leak the previous user's conversation (`:15-22`).
- `readStoredSession` / `writeStoredSession` (`:35`, `:72`) — one pointer: `session_id`, `agent_id`,
  `agent_name`, `connection_id`.
- `rememberSession()` (`:310`) — written on every open and every poll (guarded against rewriting).
- `restoreSession()` (`:359`) — resolution order: stored id → newest listed session of the same
  agent (`fallbackSession`, `:391`) → newest listed session → empty state.
- `forgetSession()` (`:342`) — on close.
- `navStack` + `backTarget` (`:569`) — descending into a subagent and coming back.
- `_pendingDrafts` (`:188`) — a message whose send failed while another session was open, held
  against the session it was typed in (`restoreDraft` `:800`, `pickUpPendingDraft` `:826`).

**Resume is solved, for one device.** What does not exist: a *list* of recent sessions, and any
server-side notion of "where this user was" (so nothing carries to another browser).

---

## 5. Odoo-native capabilities that cost nothing

Odoo gives these to any model. The question is which of them the chat can use.

### 5.1 What already exists in `views/`

`views/turnstone_session_views.xml`:

- **List view** (`:6-23`): name, owner (avatar), agent, connection, skill, state (badge),
  kind, subagent count, Odoo-record count, last activity, an "Open" button calling
  `action_open_chat`. Decorations: warning on `attention`, muted on `closed`, danger on `error`.
- **Form view** (`:25-112`): status bar, Open Chat / Refresh / Close Session buttons, and notebook
  pages Transcript, Subagents, "Odoo Records Touched".
- **Search view** (`:114-142`) — the important one, because it is the free version of everything the
  v3 mockup invents:
  - searchable fields: `name`, `skill`, `user_id`;
  - filters: **My Sessions**, **Waiting for Approval** (`state = 'attention'`), **Open**
    (`state != 'closed'`), **Touched Odoo Records** (`linked_record_ids != False`);
  - group-bys: **Owner**, **Agent**, **Skill**, **Status**.
- **Action** (`:144-154`): `list,form`, with `search_default_open` applied.

`views/turnstone_agent_views.xml` similarly has a list and a form with a `session_count` stat button
that opens that agent's sessions.

**So "group by agent / by skill / by status / by owner" and "only the ones waiting for me" already
ship — in the Sessions app, one menu item away (`views/turnstone_menus.xml:29-34`).** The chat
sidebar does none of it.

### 5.2 Free if we ask for it

- **Saved filters** (`ir.filters`) — free on the Sessions list view, no code. Persist a named search
  per user. Does not apply to an OWL sidebar, which is not a view.
- **Archive via `active`** — free, if the field is added (it is not there today). Odoo's default
  `active_test` makes `search()` skip archived rows, and `_session_list` uses `search()`, so
  archived sessions would drop out of the sidebar with zero controller changes.
- **`mail.tag`** — free tagging, because `mail` is already a dependency
  (`__manifest__.py:36`). A `Many2many` to `mail.tag` on the session gives user-editable coloured
  tags with the standard widget, no new model.
- **`mail.thread`** — available, but wrong here: the transcript is a mirrored log, not a chatter.

### 5.3 Not available

- Grouped/paged list inside a client action: OWL does not give you a search view. Anything the
  sidebar filters, sorts or groups, the client does itself over the 80 rows it was handed.
- Full-text search over transcripts: `turnstone.message.body` is a `Text` with no index and no search
  view; there is no route. (See §6.1.)

---

## 6. The actual job: find, resume, organise

Restated from the owner: *"they will have lots of sessions and history in here … its all to make
finding where you were easy … they are managing their chats and sessions and grouping things into
projects if they want to."* Three jobs. Here is each against real capability.

### 6.1 FIND a past conversation

**Works today**
- Newest-first list of up to 60 open + 20 closed sessions, with name, state, skill, kind and message
  count (`turnstone_chat.xml:149-185`). Two sessions of the same agent are distinguishable by their
  count — that was the OTI-5742 fix.
- Subagents nested under their parent, so a coordinator's work reads as one tree, not a flat pile.
- The Sessions app has name/skill/owner search + 4 filters + 4 group-bys (§5.1).

**Gap, and it is the big one: there is no search in the chat.** Not a search box, not a filter, not
a sort. A user with 80 rows scrolls.

**Small addition — no backend at all.** A client-side filter over `state.sessions` matching
`name`, `skill`, `agent_name` (all three already in `_as_list_item`) and `state`. Roughly 20 lines in
`turnstone_chat.js` plus an input in the sidebar head. It searches **titles, not transcripts** —
which is honest, and it is what Muse's "Recents" search does too.

**Small addition — one backend field.** A preview line per row, for the mockup's second line of text.
Needs: `turnstone.session.preview` — a `Char`, written during `sync_from_server()` from the first or
last user message, exposed in `_as_list_item`. Cheap, one column, one write, and it makes every row
self-describing. (Alternative with no column: extend `_list_payload`'s `_read_group` to also fetch
one `body` per session — a subquery per page, still one round trip. More fragile; a stored column is
better.)

**Real design — transcript search.** "Find the chat where I discussed the Kafka lag" cannot be
answered by titles. Needs:
- `turnstone.message.body` to be searchable: a search view on `turnstone.message`, or
- a `turnstone.session.search_text` (Text, stored, rebuilt on sync from all message bodies) plus a
  route `POST /turnstone/session/search` returning session ids with match snippets, plus an index.
- And a decision: search **this user's** sessions only (the record rules already enforce that on
  `turnstone.message`: `rule_message_own`).

This is the one place where the design has to wait for the schema, and it is worth saying so plainly:
*v3's search box is drawable; a search that searches conversations is a backend project.*

**Real design — reaching past 80 rows.** The window is 60 open + 20 closed with no cursor. Any
"everything I have ever done" surface needs pagination: an `offset`/`before_id` on `_session_list`,
or a filter/group mode that queries Turnstone-adjacent fields server-side. Name the addition:
`_session_list(include_id, offset, limit)` plus a `has_more` in the payload.

### 6.2 RESUME a conversation

**Works today — properly.** `restoreSession()` reopens what you were last looking at, with a
three-step fallback that never dead-ends (§4.3). Deep links work: any session id can open the chat at
that session (`action_open_chat` → `params.session_id`). Descending into a subagent and returning is
one click (`navStack`/`backTarget`). A failed send's text comes back with the conversation it belongs
to (`_pendingDrafts`).

**Gap.** It remembers exactly **one** session, in **one** browser's localStorage. Two consequences:
- no "recently opened" list — if you jumped to session B, session A is only findable by scrolling;
- nothing follows the user to another browser or machine.

**Small addition — no backend.** A client-side recents ring buffer in the same localStorage key
(keep the last ~8 session ids). Zero server work, and it makes a "Continue where you left off"
section real.

**Needs backend — cross-device.** A per-user pointer: `turnstone.session.preference`
(`session_id`, `user_id`, `last_opened_at`) — see §6.3, because it is the same table.

### 6.3 ORGANISE a growing pile

**Works today: nothing.** There is no favourite, no pin, no group, no tag, no rename, no archive, no
delete. The only ordering is `last_activity desc`. Tidying is limited to *closing* a session, which
is a statement about the remote workstream (`action_close`, `:563`), not a local act.

Each of the owner's three tidying verbs, with the exact schema it needs:

**(a) Favourite / pin** — *the cheapest real win, and it is a genuine schema addition.*

Two candidate shapes; the choice is a real one and worth naming:

- **`turnstone.session.favourite = fields.Boolean(default=False)`** — ~1 line of model, ~1 line in
  `_as_list_item`, a star in the row, a filter in the search view. Works perfectly for ordinary
  users, because `rule_session_own` means "your sessions" already.
  **But it is wrong for managers.** A manager sees every session (`rule_session_manager`), so a
  manager starring someone else's conversation would change *that person's* sidebar. Sessions are a
  shared-visible object for one group and a private object for another, and a Boolean on the row
  cannot express both.
- **`turnstone.session.preference`** — a small model: `session_id` (M2o, cascade), `user_id` (M2o,
  cascade), `favourite` (Boolean), `pinned` (Boolean), `last_opened_at` (Datetime),
  `group_id` (M2o, §6.3b), with `unique(session_id, user_id)`. Record rule on `user_id = user.id`.
  Rows are created lazily on first favourite/open.

  **Recommendation: the preference model.** It is the same table that cross-device resume (§6.2) and
  grouping (§6.3b) need anyway, and it is correct for managers. Cost is one small model, one ACL row,
  one record rule, and one join in `_list_payload`. If the team wants the 30-minute version first, a
  Boolean is defensible *only if* the star is hidden for users who can see others' sessions — which
  is itself a rule.

**(b) Grouping into projects** — *new model, and the mockup's folders are exactly this.*

Needs: `turnstone.session.group` — `name` (Char, required), `user_id` (M2o, required),
`sequence` (Integer), `color` (Integer, for the standard colour picker). Plus
`session.group_id` on the session — **or**, better, `group_id` on the preference row, because a group
is a per-user arrangement of conversations, not a property of the conversation. A manager reorganising
their own view must not reorganise the owner's.

Two free Odoo moves that get 80% of this without a new model:
- **`mail.tag`** — `session.tag_ids = fields.Many2many("mail.tag")`. `mail` is already a dependency,
  the widget (`many2many_tags`) is free, tags are coloured by default, and tags are the natural Odoo
  idiom for exactly this. The difference from a folder: a session can carry several tags, which is
  arguably right for "Kafka war room" *and* "urgent".
- **Group-by on the existing search view** — `by_agent`, `by_skill`, `by_state`, `by_user` already
  ship (§5.1). If "grouping" only has to mean "show me my chats grouped by agent", it is done, in the
  Sessions app, today.

**Cut versus build:** a *folder tree* is a new model + UI. A *tag* is one field. A *group-by* is zero
code. The design should pick one and say why.

**(c) Tidying — hiding what you are done with** — *one field, and Odoo does the rest.*

Needs: `turnstone.session.active = fields.Boolean(default=True)`. That single line gives:
- Odoo's archive/unarchive action and the "Archived" filter in the search view for free;
- automatic exclusion from the sidebar, because `_session_list` uses `Session.search(...)` and
  `active_test` is on by default — **no controller change**;
- no effect on Turnstone, so it is a pure local tidy.

The distinction to keep straight: **`action_close` is "I am done with this workstream"; archive is
"get this row out of my way".** Both are wanted; they are not the same verb.

**(d) Rename** — *capability exists, surface does not.*

`name` is a writable `Char` (`:68`) and the ACL grants write. `sync_from_server()` only overwrites it
while it is still "New session" (`:866-871`), so **a user's rename survives every poll** — that
behaviour is already correct, it just has no UI. Needs: an input or an inline edit in the header plus
`POST /turnstone/session/rename` (or an ORM `write`). ~20 lines. This is the cheapest "make it mine"
affordance in the whole product and it is already fully backed.

**(e) Which rows to group by.** Worth noting for the designer: `last_activity` is in *both* payloads
and never rendered (§3.1). Time-based grouping — Today / Yesterday / Previous 7 days / Older — needs
**no new data at all**, only a formatter and a bucket function on the client. That makes recency
grouping the second-cheapest organisation win, after rename.

---

## 7. Artifacts 226 and 227 (v3) — every element classified

Legend: **EXISTS** = in the product now · **DERIVABLE** = no new data, only new rendering or a
client-side computation over what the payload already carries · **NEEDS BACKEND** = new field, model
or route · **CUT** = do not build.

Both artifacts draw Odoo's own chrome (top bar, breadcrumb, systray). §2 of
`design/references-agentic-chat.md` establishes we own `.o_content` only, and the chat action
declares no control panel — so that chrome is Mislabelled rather than ours; it is classified as CUT
below for completeness.

### 7.1 Artifact 226 v3 — the session list

| # | Element | Verdict | Basis / data it needs |
|---|---|---|---|
| **Odoo chrome** ||||
| 1 | Navbar burger + brand "Turnstone" | CUT | Odoo's `.o_main_navbar`; not ours to draw |
| 2 | Navbar menu: Chats / Agents / Sessions / Live / Schedules / Audit / Configuration | EXISTS (mislabelled) | Real menu is `views/turnstone_menus.xml:15-92`: "Agent Chat", "Agents", "Sessions", "Live Activity", "Audit Log", "Configuration", and **"Schedules" is "Scheduled Jobs" under Configuration**, not top-level |
| 3 | Systray `◔ ✉ ⚙` + avatar | CUT | Odoo's `.o_menu_systray`; ours only if we register systray items (separate feature) |
| 4 | Breadcrumb "Turnstone › Chats" | CUT | Client actions get no breadcrumb; the chat owns no control panel |
| 5 | `⚙ Preferences` / `? Help` control-panel pills | CUT | No control panel exists; Preferences is Odoo's own Settings menu |
| **Icon rail (64px)** ||||
| 6 | Rail container | CUT | #5843 §3 already rules the rail out as primary nav (duplicates the navbar); the sidebar is the content index |
| 7 | Icon "Chats" + amber pulse | CUT as an icon; the pulse is EXISTING information | Pulse state = `has_pending_approval` (already in the payload). Put it on the sidebar head, not on a nav icon |
| 8 | Icon "Search" | NEEDS BACKEND | No search anywhere. See §6.1 |
| 9 | Icon "Notes" | CUT | No notes concept in the codebase |
| 10 | Icon "Ideas" | CUT | No ideas concept |
| 11 | Icon "Tasks" | CUT | No task concept in the chat (Automations is a different app) |
| 12 | Icon "Boards" | CUT | No board concept |
| 13 | Icon "New chat" | EXISTS, relocated | Today: the `+` in the sidebar head (`.xml:12-15`) |
| 14 | Icon "Exports" | CUT | No export route, no export anywhere in the module |
| 15 | Icon "Settings" | CUT | Duplicates Odoo's Settings |
| **List column** ||||
| 16 | "Chats" pill with hamburger | DERIVABLE | Rename the `Sessions` span (`.xml:10`); no new data |
| 17 | Search field "Search" | NEEDS BACKEND (titles-only version: no backend — see §6.1) | Client-side filter over `name`/`skill`/`agent_name` needs nothing; transcript search needs `message.body` searchable |
| 18 | Overflow `···` beside search | CUT | No bulk actions to put in it; it would open an empty menu |
| 19 | Group label "Pinned 2" | NEEDS BACKEND | `pinned` on the preference model (§6.3a) |
| 20 | Group label "Favourites 2" | NEEDS BACKEND | `favourite` on the preference model (§6.3a) |
| 21 | Group label "Kafka war room 3" (user group) | NEEDS BACKEND | `turnstone.session.group` + `group_id` (§6.3b), or `mail.tag` |
| 22 | Group label "Everything else" | DERIVABLE | The remainder of the list; pure client logic |
| 23 | Row circular letter avatar `K/C/3/W/R/S/L/H/O` | DERIVABLE | `name[0]`. (`turnstone.agent.color` exists but is **not** in the payload and is rendered nowhere) |
| 24 | Row status dot on the avatar (amber / green) | EXISTS (as text today) | `state` in payload; today it is `stateLabel()` text (`.xml:170`). Amber = `attention`, green = `idle` — but note the model has no "connected" notion, so a *green* dot must mean "ready", not "live" |
| 25 | Row name | EXISTS | `s.name` |
| 26 | Row star `★` | NEEDS BACKEND | `favourite` (§6.3a) |
| 27 | Row relative time "11:41 / Yesterday / Fri / Nov 21" | DERIVABLE | `last_activity` is in the payload and **never rendered today**. Formatter only |
| 28 | Row preview line | NEEDS BACKEND (small) | Not in `_as_list_item`. `turnstone.session.preview` Char written on sync (§6.1) |
| 29 | Preview prefixed "You:" | NEEDS BACKEND (same field) | Same |
| 30 | Row meta "Scout · 86 messages" | EXISTS | `agent_name` (in payload, unrendered in the row) + `message_count` (rendered today as "N msg") |
| 31 | Row "Waiting for your go-ahead" amber line + pulse | EXISTS (rendering differs) | `has_pending_approval`, today a "!" badge (`.xml:164`). The plain-language *sentence* is drawing, not data |
| 32 | Row hover kebab `···` | NEEDS BACKEND | Per-row actions: favourite (§6.3a), group (§6.3b), rename (§6.3d), archive (§6.3c). Each needs its schema. Today there are **no** per-row actions |
| 33 | Active row highlight | EXISTS | `.o_ts_active` (`.xml:154`, `.scss:17-20`) |
| 34 | Empty state: icon + "Start a conversation" + "New chat" pill | EXISTS / DERIVABLE | Sidebar has "No sessions yet." and the detail pane has `fa-comments` + a sentence (`.xml:151`, `:203`); the pill is the existing `+` |
| **Detail pane** ||||
| 35 | "Pick a conversation on the left — or start a new one." | EXISTS | `.xml:202-204` |
| **File-in-group bottom sheet** ||||
| 36 | Sheet scrim + grab handle | DERIVABLE | Pure presentation; the approval pattern is not reused but the components (`alert`, Bootstrap modal) exist |
| 37 | "Pin to top" | NEEDS BACKEND | `pinned` (§6.3a) |
| 38 | "Favourite" | NEEDS BACKEND | `favourite` (§6.3a) |
| 39 | "File in a group" header | NEEDS BACKEND | `group_id` (§6.3b) |
| 40 | Group rows "Kafka war room" / "Cars" | NEEDS BACKEND | `turnstone.session.group` (§6.3b) |
| 41 | "New group…" | NEEDS BACKEND | Same model |
| **Search state** ||||
| 42 | "Recents" group label | NEEDS BACKEND for cross-device, DERIVABLE for one device | Local: a localStorage ring buffer (§6.2). Cross-device: the `last_opened_at` preference row |
| 43 | Two result rows with name + preview + time | NEEDS BACKEND (preview) | Same as #28 |

### 7.2 Artifact 227 v3 — the conversation

| # | Element | Verdict | Basis / data it needs |
|---|---|---|---|
| **Odoo chrome** ||||
| 44 | Navbar + menu + systray | CUT | As #1-3 |
| 45 | Breadcrumb "Turnstone › Chats › *session name*" | CUT | No control panel. The session name is in **our** header today (`.xml:218`) — keep it there |
| 46 | `★ Favourite` control-panel pill | NEEDS BACKEND | `favourite` (§6.3a), and it belongs in our header, not in chrome |
| 47 | `··· More` control-panel pill | NEEDS BACKEND | No menu exists; actions it would hold are §6.3 |
| **Icon rail** ||||
| 48 | Rail + 9 icons | CUT | As #6-15 |
| **Turns** ||||
| 49 | Turn header "You" | EXISTS | `m.role === 'user'` → "You" (`.xml:335`) |
| 50 | Turn header "Kafka Ops" (agent name as speaker) | DERIVABLE | `session.agent_name` is in the payload; today the label is the constant "Agent" |
| 51 | Turn header time "11:02" | NEEDS BACKEND | **No per-message timestamp exists.** `sequence` is not a time (`turnstone_message.py:21-22`); `_render()` discards the `timestamp` Turnstone sends (`:70-110`). Needs a `sent_at` Datetime on `turnstone.message`, written in `_render()`, exposed in `_as_dict().messages[]` |
| 52 | User turn as plain words (`.user-said`) | EXISTS | `o_ts_user` + `.o_ts_bubble` right-aligned (`.scss:37-40`); restyle, not re-data |
| 53 | Assistant reply as one prose column (`.reply`) | EXISTS | Markdown-rendered into `o_ts_body o_ts_md` (`.xml:339`, `markdown.js:97`). Today it is a bubble with `max-width:80ch` (`.scss:28`) — the "no bubble" change is pure styling |
| 54 | Answer-first bold lead (`<strong>`) | DERIVABLE | `renderMarkdown` handles `**bold**` (`markdown.js:40-80`); whether the *answer* is bold is the agent's writing, not ours |
| **Thinking element** ||||
| 55 | Collapsed `.think` "Thought for 9 seconds · checked 2 things" | NEEDS BACKEND | Three missing pieces: (a) **duration** — nothing records it; (b) **per-span tool count** — `tool_call_count` is per *session*, not per span; (c) the span grouping itself is a client concept, but the timing is data. Needs: `sent_at` per message (#51) + a per-turn or per-span tool count |
| 56 | `.think` expanded: "Reasoning" prose | NEEDS BACKEND | **Agent reasoning is discarded at sync** — `_render()` skips every `system` row that is not an output-guard notice (`turnstone_message.py:99-101`). Needs a new role or a `reasoning` column, plus a decision on whether non-admins may read it (the analyst's own v1 open question) |
| 57 | `.think` expanded: "Ran" + command block | NEEDS BACKEND | `tool_names` stores **names only**, and tool bodies are truncated to **280 chars** (`:96`). Arguments/commands are not in the mirror |
| 58 | `.think` expanded: "Checked last Tuesday's record" step | NEEDS BACKEND | Not a stored thing — it is prose about reasoning (#56) |
| 59 | `.think.live` "Working — checking the pods…" | EXISTS | `state === 'thinking'` + `session.activity` renders as `o_ts_activity` today (`.xml:344-352`) |
| **Approval** ||||
| 60 | In-flow amber line "Waiting for your go-ahead" + pulse | EXISTS (rendering differs) | `pending_approvals` is a warning alert today (`.xml:354`). Restyle only |
| 61 | "Review" button opening a sheet | DERIVABLE | `preview` is already in `_flatten_approvals()` (`turnstone_session.py:1398`) — there is something to review |
| 62 | Sheet title as a plain-language question ("Restart the two fulfilment consumers?") | NEEDS BACKEND | The tool name (`mcp__odoo__odoo_create`) and its args are what we have; a *human sentence* is not stored. Needs either an agent-provided `approval_label` (Turnstone does emit one — `_flatten_approvals` falls back to it) or a summary field |
| 63 | Sheet `.plain` explanation ("Both pods restart together…") | NEEDS BACKEND | Same — prose about consequences is not in the payload |
| 64 | Sheet `.cmd` exact command block | NEEDS BACKEND | Truncated at 280 chars in the mirror (`turnstone_message.py:96`); full args are not stored |
| 65 | "Go ahead" / "Not now" | EXISTS | `action_approve(approved)` (`:479`) → `POST /turnstone/session/approve` (`controllers/main.py:381`). Note `feedback` is accepted by the route and **never sent** by the client — free capability |
| **Suggestion chips** ||||
| 66 | Three dashed chips ("Go ahead — restart both consumers", …) | NEEDS BACKEND | **Nothing produces suggested replies.** `_as_dict()` has no suggestions key; there is no `suggestions` field on any model. (The mock server has canned replies, `docker/mock-turnstone/state.py`, but that is a test fixture, not a capability.) This is the largest invented feature in v3 |
| **Composer** ||||
| 67 | One pill, `+` left | EXISTS, regrouped | The "Attach" label + file input (`.xml:432-440`); today it is a separate row above the composer and only when `session.supports_attachments` (coordinator sessions only — `_compute_supports_attachments`, `:172`; field at `:77-80`) |
| 68 | Mic icon | CUT | No voice input anywhere in the module |
| 69 | Send button | EXISTS | `.xml:465-467`, `send()` (`.js:862`) |
| 70 | Placeholder "Message" | EXISTS | Today "Ask the agent to do something…" (`.xml:459`) |
| 71 | No toolbar above the composer | EXISTS (by construction) | There is no toolbar today either |
| **Right context panel** ||||
| 72 | Panel container, same surface + hairline | DERIVABLE | #5843 §3 already adopts it; Odoo precedent is the form chatter rail |
| 73 | Avatar circle `K` | DERIVABLE | Initial of `agent_name`. `turnstone.agent.color` exists (`turnstone_agent.py:33`) but is **not in the payload** — exposing it would be a 1-line addition |
| 74 | Name "Kafka Ops" | EXISTS | `session.agent_name` (already in the header, `.xml:224`) |
| 75 | Green dot + "Connected" | NEEDS BACKEND | **There is no per-session connectivity state.** `session.state` is Turnstone's workstream state (draft/idle/thinking/attention/error/closed), not a connection. `turnstone.connection.status` / `status_ok` exist (`turnstone_connection.py:74-75`) but are **not in the bootstrap session payload**. Cheapest fix: add `connection_status_ok` to `_as_list_item`/`_as_dict`. As drawn ("Connected" per conversation) it is not the same thing as session state and must not be faked with it |
| 76 | Icon strip (4 icons) | CUT | No actions behind them; they would be decoration |
| 77 | "2 waiting on you" collapsible, count | DERIVABLE | `pending_approvals.length` |
| 78 | · item title "Restart the two fulfilment consumers?" | NEEDS BACKEND | Human sentence — as #62 |
| 79 | · item subtitle "Your go-ahead is the only thing holding it" | NEEDS BACKEND | As #63 |
| 80 | Collapsible "Today" / "Yesterday" groups of completed actions | NEEDS BACKEND | **There is no per-session activity log.** The nearest real thing is `linked_record_ids` (Odoo records touched), which has **no timestamp** (`turnstone_linked_record.py:22-40`) and records "what", not "checked X". This is a new model or a new column plus a new UI concept |
| 81 | Item "Checked orders-topic lag · 11:02" | NEEDS BACKEND | As #80, and needs a time |
| 82 | "See all scheduled tasks" link | CUT | Schedules are **server-wide and manager-only** (`/turnstone/schedules`, `controllers/main.py:535-573`); there is no per-session schedule to see all of |
| 83 | Check-circle "done" glyphs on rows | NEEDS BACKEND | Follows #80 — there is nothing to mark done |
| **Phone** ||||
| 84 | Rail hidden, context panel hidden, full-bleed conversation | DERIVABLE | Pure CSS — **and today there are zero media queries** (`grep -c "@media"` → 0), so phone layout is genuinely unimplemented, not merely undrawn |
| 85 | Approval as a bottom sheet on phone | EXISTS (as an inline alert) | `resolveApproval()` works at any width; the sheet is presentation |

### 7.3 The cut list, in one place

**CUT — do not build, no data and no plan for any:**

- The 64px icon rail as navigation, and 8 of its 9 icons (Notes, Ideas, Tasks, Boards, Exports,
  Settings, Search-as-rail-icon). Keeps nothing but "New chat", which already exists.
- Odoo navbar / breadcrumb / systray / control-panel pills — not ours to draw, and the chat has no
  control panel.
- The search-row overflow `···` (no bulk actions to hold).
- `★ Favourite` and `··· More` as *control-panel* pills (the actions are real; the chrome is not).
- The mic.
- The 4-icon context-panel strip.
- "See all scheduled tasks" in a per-session panel (schedules are global and manager-only).
- Suggestion chips (§7.2 #66) — the single biggest invention in v3. Nothing generates them.

**NEEDS BACKEND before it can be drawn honestly** (14 distinct additions; the schema list is §8).

### 7.4 The verdict in one line

Of 85 classified elements (counted from §7.1 and §7.2, one row each, numbered 1-85):
**21 exist** · **12 are derivable** from data already in the payload · **33 need backend work** ·
**19 should be cut**. The composition (prose column, hairlines, context beside the conversation, one
composer) survives intact — it is layout, and layout is free.
What does not survive is the *organising layer*: nearly every pill, group, badge and panel that
implies the product knows something about your pile is drawn on data that does not exist yet.

---

## 8. The schema additions, named (the most useful page here)

Ordered by cost. Items 1–4 are each a single field and each unlocks a whole mockup section.

| # | Addition | Where | Unlocks |
|---|---|---|---|
| 1 | `turnstone.session.active = fields.Boolean(default=True)` | `models/turnstone_session.py` | Archive/unarchive, "Archived" filter, and **the row leaves the sidebar with no controller change** (`_session_list` uses `search()`, `active_test` is on). §6.3c |
| 2 | `turnstone.session.preview = fields.Char` written in `sync_from_server()` | session model + `_as_list_item` | The mockup's preview line, and the honest minimum for "tell two chats apart". §6.1 #28 |
| 3 | rename route `POST /turnstone/session/rename` (or ORM write) + an editable name in the header | `controllers/main.py`, `.xml:218` | "Make it mine". `name` is already writable and already survives sync. §6.3d |
| 4 | `turnstone.session.connection_status_ok` (or `connection_status`) in `_list_payload`/`_as_dict` | session serialisers | A truthful "Connected" indicator. **Do not** substitute `state`. §7.2 #75 |
| 5 | `turnstone.message.sent_at = fields.Datetime` written in `_render()` | `models/turnstone_message.py:70`, `_as_dict().messages[]` | Every timestamp in the conversation: turn headers, "2h ago", and the *basis* for any span duration. §7.2 #51 |
| 6 | Recents ring buffer in the existing localStorage key | `turnstone_chat.js` only | "Continue where you left off" as a list, one device. No backend. §6.2 |
| 7 | Client-side title filter over `state.sessions` | `turnstone_chat.js` + sidebar head | A search box that searches **titles**, honestly labelled. No backend. §6.1 |
| 8 | **`turnstone.session.preference`**: `session_id` M2o cascade, `user_id` M2o cascade, `favourite` Boolean, `pinned` Boolean, `last_opened_at` Datetime, `group_id` M2o; `unique(session_id, user_id)`; ACL + `user_id = user.id` rule | new model | Favourite (correct for managers too), cross-device resume, and the row kebab. §6.3a |
| 9 | **`turnstone.session.group`**: `name` Char required, `user_id` M2o required, `sequence` Integer, `color` Integer; plus `group_id` on the preference row | new model | Folders / projects. §6.3b |
| 9b | *Alternative to 8+9:* `turnstone.session.tag_ids = Many2many("mail.tag")` | session model | Coloured, multi-value tagging with the free `many2many_tags` widget — `mail` is already a dependency (`__manifest__.py:36`). Much cheaper; different UX (tags, not folders) |
| 10 | Transcript search: search view on `turnstone.message` **or** `turnstone.session.search_text` Text + `POST /turnstone/session/search` | controller + model + index | "Find the chat where I discussed X". The one genuinely large item. §6.1 |
| 11 | Pagination: `_session_list(include_id, offset, limit)` + `has_more` | `controllers/main.py:116` | Reaching past the 80-row window at all. §6.1 |
| 12 | Per-span reasoning + tool arguments: a `reasoning` column or new role in `_render()`, and tool bodies **not** truncated at 280 chars | `models/turnstone_message.py:70-110` | The thinking element. Also needs the disclosure decision: may non-admins read reasoning? §7.2 #55-58 |
| 13 | Per-turn / per-span tool count (or derive from `sent_at` + tool rows once #5 lands) | message model | "checked 2 things" |
| 14 | Human-readable approval summary: keep Turnstone's `approval_label` on the session (`pending_approval_json` already carries the item) or add a summary column | session model | "Restart the two fulfilment consumers?" and its explanation. Today only the tool name and a truncated `preview` exist |
| 15 | Per-session activity log (model or column, with a timestamp) | new | The "Today / Yesterday" context panel. Largest of all; also the least justified — consider cutting it rather than modelling it |

---

## 9. Things worth telling the designer directly

1. **The organising layer is mostly not there.** Favourite, pin, group, tag, archive, rename, search,
   per-row menu: **none of them exist.** The one thing that does exist is *resume*, and it works well.
2. **`last_activity` is already in the payload and drawn nowhere.** Relative times on rows cost
   nothing but a formatter.
3. **Two time-stamped things in the mockups are impossible today**: a per-message time, and a
   "thought for N seconds". Both need `sent_at` on the message first.
4. **"Connected" must not be faked from `state`.** There is no connectivity concept in a session;
   `state` means "the agent is idle/thinking/attention", which is a different sentence.
5. **The list is a window, not a corpus** — 60 open + 20 closed, no cursor. Any surface that implies
   "all my history" is a backend project before it is a design.
6. **Phone is unimplemented, not merely undrawn.** Zero media queries; the sidebar is a fixed 260px.
7. **Rename is the cheapest real win in the whole brief** — the field is writable, the ACL allows it,
   and the sync logic already preserves a user's title. It needs a route and an input, nothing else.

---

## 10. Files read

- `addons/turnstone_integration/static/src/js/turnstone_chat.js` (1166 lines)
- `addons/turnstone_integration/static/src/xml/turnstone_chat.xml` (475)
- `addons/turnstone_integration/static/src/scss/turnstone_chat.scss` (273)
- `addons/turnstone_integration/static/src/js/markdown.js`, `turnstone_live.js`
- `addons/turnstone_integration/static/src/xml/turnstone_live.xml`
- `addons/turnstone_integration/models/turnstone_session.py` (1420)
- `addons/turnstone_integration/models/turnstone_message.py` (174 in this revision's readable scope)
- `addons/turnstone_integration/models/turnstone_agent.py`, `turnstone_linked_record.py`,
  `turnstone_subagent.py`, `turnstone_connection.py`, `res_config_settings.py`
- `addons/turnstone_integration/controllers/main.py` (782)
- `addons/turnstone_integration/views/turnstone_session_views.xml`, `turnstone_menus.xml`,
  `turnstone_agent_views.xml`, `turnstone_live_views.xml`, `turnstone_schedule_views.xml`,
  `res_config_settings_views.xml`
- `addons/turnstone_integration/security/turnstone_security.xml`, `ir.model.access.csv`
- `addons/turnstone_integration/__manifest__.py`
- `docker/mock-turnstone/state.py` (to check what the mock preserves vs what the mirror stores)
- Artifacts 226 v3 and 227 v3, and `design/references-agentic-chat.md` (OTI-5843)
