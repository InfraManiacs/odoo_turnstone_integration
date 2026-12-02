# The browser smoke harness — repeatable chat screenshots, and why every frame is asserted first

`scripts/browser-smoke.mjs` is how this project produces browser evidence. One command drives a real
Chromium against the dev stack, logs in, opens Agent Chat and writes a known set of screenshots: the
conversation rail and a seeded conversation, each at 1440 and 390 pixels, in light and dark, for both
seeded logins.

It exists because UI reviews here were previously done with ad-hoc browser scripts, rewritten each
time. This project has already been burned by evidence taken from the wrong revision, so the harness
is built around one rule: **a screenshot must never be able to lie.**

```sh
scripts/dev-up.sh            # the stack at http://localhost:8169
npm install                  # playwright is a devDependency; there is no build step
npm run browser-smoke        # or: OTI_HEADED=1 npm run browser-smoke:headed, to watch it
```

A run takes about forty seconds and writes `artifacts/browser-smoke/<timestamp>/`: sixteen PNGs (two
logins × two surfaces × two widths × two themes) plus a `manifest.json` recording every check, every
file with its byte size, and the error if it failed. `artifacts/` is gitignored.

## How it asserts, not just photographs

Every screenshot is preceded by a check, and any failure exits non-zero immediately:

| Check | What it catches |
|---|---|
| the rail rendered rows and section headings | an empty listing — evidence with nothing in it |
| the conversation rendered turns, its header names the session clicked | the wrong session |
| the root carries `o_ts_conv_open` | a 390px "conversation" shot that is really the list |
| `.o_ts_rail`/`.o_ts_main` compute to the theme's token colour | a light screenshot filed as dark |
| `elementFromPoint` at the composer input's centre returns the composer | an overlay parked over the input |
| the PNG is above a byte floor | a flat frame from a crashed renderer |
| a screenshot name is written once per run | two users overwriting each other's files |

Each failure was verified by injecting the fault: a wrong password reports the form's own
`Wrong login/password`; a closed port names `dev-up.sh`; a renamed selector prints the page's actual
text so the reader sees the chat mounted and the selector was wrong.

## How it drives Odoo

Playwright replaces the Chrome DevTools Protocol client that
`browser-verification-without-turnstone.md` describes, but none of its gotchas go away. All of them
are encoded in the script with their reason beside them:

- **Boot `/odoo`, wait for `.o_main_navbar`, then `doAction(xmlid)`.** Never navigate to
  `/odoo/action-162` after login — with `--dev=reload` the service worker can answer `/odoo/offline`
  while assets rebuild.
- **Address the action by XML-ID, not numeric id.** `doAction` resolves
  `"turnstone_integration.action_turnstone_chat"` itself; looking the id up in `ir.model.data` is an
  AccessError for a non-admin, and the ordinary seeded login is exactly that.
- **A fresh browser context per user and per viewport** — stale cookies and a stale `localStorage`
  pointer make the Recents ring and session restore lie.
- **`click(submit, {noWaitAfter: true})`.** The default waits for scheduled navigations to settle,
  and a cold `--dev=reload` asset build takes tens of seconds, so the click times out and reports a
  login failure that is only a slow first load. The harness races the URL against an error banner.
- **`emulateMedia` for the theme.** Stock Odoo 19 never writes `data-bs-theme`, so setting it
  produces a screenshot of the light theme labelled dark.

## Gotchas

**Each login needs its own conversation.** Record rules mean `oti-user` cannot see any of
`oti-admin`'s sessions, so one shared conversation name works for one login and fails the other. The
pairing lives in the `USERS` constant; the ordinary user gets the richer six-turn multi-tool run.

**Two users sharing a filename silently halves the evidence.** The first version named files
`rail-1440-light.png` for both logins, so a run reported sixteen screenshots while the folder held
eight — and the survivors were not the ones the summary described. Names now carry the user, and
`shoot()` refuses a name already used in the run.

**Rail shots must precede opening a conversation.** At 390px the open state sets `display: none` on
`.o_ts_rail`, so a rail shot taken later would capture the conversation.

**`oti-user` must be an internal user to see the web client at all.** Seeded without
`base.group_user`, `/odoo` bounced it to `/web/login_successful` while the JSON-RPC routes kept
answering — which is why the dev stack's own checks passed. The seed now grants it. See
`local-dev-environment.md`.

## Key files

- `scripts/browser-smoke.mjs` — `Smoke`, `signIn`, `applyTheme`, `captureRail`, `openConversation`,
  `captureConversation`, `assertComposerReachable`, `shoot`.
- `package.json` — `playwright` devDependency, `browser-smoke` scripts.
- `scripts/dev-up.sh`, `scripts/dev-seed.py` — the stack and fixtures the harness requires.
- Selectors, from `static/src/xml/turnstone_chat.xml`: `.o_turnstone_chat`, `.o_ts_rail`,
  `.o_ts_rail_row`, `.o_ts_rail_row_on`, `.o_ts_rail_name`, `.o_ts_rail_open`,
  `.o_ts_rail_group_name`, `.o_ts_main`, `.o_ts_turn`, `.o_ts_head_name`, `.o_ts_composer`,
  `.o_ts_pill_input`.
