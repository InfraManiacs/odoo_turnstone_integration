"""A person's own folders for their chats: "Kafka war room", "Invoices".

WHY A MODEL AND NOT A TAG

``design/chat-inventory.md`` item 9 is the owner asking to "group things into
projects if they want to". The approved mockup draws a **folder**: one place a
chat lives, dragged into it, with a name the person chose. That is single
membership, and it is deliberately not ``res.groups``-shaped and not
``tag_ids``-shaped:

* a tag set is a many2many, so "which folder is this chat in" has no answer,
  and the sidebar cannot draw a tree;
* ``res.groups`` is Odoo's *permission* vocabulary. A folder called "Kafka war
  room" would then be a security group with no ACL, and somebody would
  eventually give it one.

The membership itself is **not** a field on ``turnstone.session``, for exactly
the reason ``turnstone.session.preference`` exists: ``rule_session_manager``
lets a Turnstone Administrator read every session, so a ``group_id`` on the
session would be one folder shared by its owner and every manager who can open
it — a manager filing a chat would move it in somebody else's sidebar. The
folder a chat is in is therefore per user, and it lives on the preference row
(``turnstone.session.preference.group_id``).

WHOSE FOLDER IT IS

``user_id`` is required and defaults to the person asking, and the record rules
in ``security/turnstone_security.xml`` scope a group to its owner: a user sees
their own folders and nobody else's. A manager may READ every folder — the same
read-everything privilege they hold on sessions and preferences, and the one
that answers "how does this team organise its work" — but writes none of
another person's, because a manager who could rename or delete somebody's
folder could silently empty their sidebar.

``unique(user_id, name)`` is per user, not global: two people may each have a
"Kafka war room", which is the whole point of the folders being personal.
"""

from odoo import api, fields, models


class TurnstoneSessionGroup(models.Model):
    _name = "turnstone.session.group"
    _description = "Turnstone Session Group"
    # The person's own order first, then the name, so two folders left at the
    # same sequence do not swap places between reloads.
    _order = "sequence, name"

    name = fields.Char(
        required=True,
        help="What this person calls the folder. Their own words, not a "
             "controlled list: folders are a personal way of finding things "
             "again, not a taxonomy the team has to agree on.",
    )
    user_id = fields.Many2one(
        "res.users", string="User", required=True, index=True,
        ondelete="cascade", default=lambda self: self.env.user,
        help="Whose folder this is. Defaults to the person asking, and a "
             "folder is never created on somebody else's behalf.",
    )
    sequence = fields.Integer(
        default=10,
        help="Where this person put the folder in their own list. Lower "
             "first, like every other sequenced list in Odoo.",
    )

    _user_name_uniq = models.Constraint(
        "unique(user_id, name)",
        "This user already has a group with that name.",
    )

    @api.model
    def _mine(self):
        """The caller's OWN folders, in their own order.

        Not `search([])`. `rule_group_manager` widens *reading* to every folder
        in the database, so for a manager the rules alone answer with the whole
        team's folders — and this list is what a *chooser for the caller's own
        sidebar* is built from. Offering somebody else's folder there is a
        button whose only possible outcome is `_check_group_owned()`'s refusal,
        and it puts a colleague's folder names on a rail that is supposed to be
        personal.

        A manager still reads every folder through `search([])` (that is the
        team-organisation question the manager rule exists for); this method is
        the narrower read the sidebar wants, and the explicit `user_id` term is
        what makes it narrower.
        """
        return self.search([("user_id", "=", self.env.uid)])
