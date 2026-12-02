"""One personal setting on the user: which palette the chat draws in.

WHY THIS IS A FIELD ON ``res.users``

Odoo 19 has no user theme setting. ``$enable-dark-mode: false`` in web's
``bootstrap_overridden.scss`` means Bootstrap never emits ``[data-bs-theme]``
selectors, ``ir.http.color_scheme()`` returns ``light`` unconditionally, there is
no theme field on ``res.users`` and nothing anywhere writes ``data-bs-theme``
(see ``discoveries/chat-ui-defects-round1.md`` §1, measured in a live DOM).

The chat used to fill that gap by reading ``@media (prefers-color-scheme)`` —
the **operating system's** preference, which is a fact about the machine and not
about the person using Odoo. That is why someone on a dark desktop saw a dark
chat inside Odoo's light chrome: two apps, two themes, one screen.

The honest model for "how do I like my chat" is a per-user field, because that
is what it is: a personal choice that follows the person to another browser and
another machine. It is deliberately *not* an ``ir.config_parameter`` — that
would be one palette for the whole database, and the person on the dark Mac
would be choosing for everybody.

WHY THE DEFAULT IS ``light``

Because Odoo is light. A chat that matches the chrome around it is the
unremarkable, correct default; dark is a deliberate choice, not an accident of
what time of day the desktop is in.
"""

from odoo import fields, models


class ResUsers(models.Model):
    _inherit = "res.users"

    turnstone_chat_theme = fields.Selection(
        selection=[("light", "Light"), ("dark", "Dark")],
        string="Turnstone Chat Theme",
        default="light",
        required=True,
        help="The palette the Turnstone chat draws in. Odoo itself is "
             "light-only in this version, so the default matches the "
             "surrounding chrome; dark is a personal choice.",
    )

    @property
    def SELF_WRITEABLE_FIELDS(self):
        """Let a user change **their own** chat theme, and nobody else's.

        ``base.group_user`` holds read-only access on ``res.users`` (ACL
        ``1,0,0,0``), so without this a chat theme could only be set by an
        access-rights manager — which would make a purely cosmetic personal
        preference into an administrator's job. ``res.users.write()`` consults
        this list when the recordset is the caller themself and, only when every
        key being written is on it, writes through ``sudo()``; a write to
        anybody else's record still takes the normal path and is refused. That
        is exactly the rule wanted here, and it is the platform's own mechanism
        (``calendar``, ``hr`` and ``im_livechat`` extend this list the same
        way) rather than a bespoke check in this module's route.
        """
        return super().SELF_WRITEABLE_FIELDS + ["turnstone_chat_theme"]
