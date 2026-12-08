"""Bring the six ws-dev-* VIEW transcripts back to the seed spec.

    docker compose -p oti_dev -f docker-compose.dev.yml exec -T odoo \\
      odoo shell --config=/etc/odoo/odoo.conf -d turnstone_dev \\
      < scripts/repair-dev-views.py

WHY THIS IS NEEDED, AND WHY IT IS NOT A PRODUCT DEFECT
------------------------------------------------------
`turnstone.message._replace_transcript` refuses a page that is SHORTER than the
mirror and is not a prefix of it, and refuses an empty page over a non-empty
mirror. Both refusals are correct: they are what a node that has not loaded
history yet answers, and clearing on one would delete a conversation the user
came to read (OTI-5729, decisions/001-durable-transcript-architecture.md).

That guard is also why a drifted dev stack cannot repair itself. When the mock
was re-seeded underneath a view that had been written by an EARLIER seed (or by
UI activity), the view keeps its leftover turns and `sync_note` says why:

    ws-dev-3  "Turnstone returned 2 of 4 stored turns, and not as the beginning
               of this session's transcript — a partial or bounded response."
    ws-dev-5  "Turnstone returned no message history, so the 5 stored turn(s)
               were kept rather than cleared."

Desired state is the seed spec, and only a caller that KNOWS the remote
transcript changed can say so. That is what `authoritative=True` means
(`turnstone_session.sync_from_server`), and it is the flag `action_rewind`
already passes after it drops turns. This script passes it for the eight seeded
ws_ids only.

WHAT IT TOUCHES
---------------
`s.ws_id` starting with `ws-dev-` only, and only their VIEW (`turnstone.message`).
`turnstone.turn` is append-only and is never deleted: turns the view stops
showing are annotated `superseded`, which is exactly what that table is for. No
other ticket's sessions are read or written.

Run it after a mock re-seed has left a session's view longer than its spec.
"""
SEED_PREFIX = "ws-dev-"
DRIFTED = ["ws-dev-1", "ws-dev-2", "ws-dev-3", "ws-dev-3-child", "ws-dev-4", "ws-dev-5", "ws-dev-6"]

Session = env["turnstone.session"].sudo()

for ws_id in DRIFTED:
    session = Session.search([("ws_id", "=", ws_id)], limit=1)
    if not session:
        print("repair: %-14s not present, skipped" % ws_id)
        continue
    before = len(session.message_ids)
    detail = session._fetch_detail()
    if detail is None:
        print("repair: %-14s answered 404; left alone" % ws_id)
        continue
    messages = detail.get("messages")
    if not isinstance(messages, list):
        print("repair: %-14s detail carried no message list; left alone" % ws_id)
        continue
    session._apply_detail(session._detail_vals(detail), messages, authoritative=True)
    session.invalidate_recordset()
    after = len(session.message_ids)
    print("repair: %-14s %d -> %d view turn(s), state=%s remote_gone=%s%s"
          % (ws_id, before, after, session.state, session.remote_gone,
             "" if before == after else "   (repaired)"))

env.cr.commit()
print("repair: committed — the view now matches what the mock serves")
