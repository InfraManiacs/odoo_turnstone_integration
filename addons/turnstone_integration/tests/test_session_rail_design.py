"""The session rail (OTI-5873) is built to the approved v4 mockup, and stays so.

Three of this ticket's acceptance criteria are statements about the *source* of
the rail rather than about its behaviour on a request:

1. every colour comes from a CSS custom property, defined once, with a light
   and a dark value;
2. nothing on the inventory's cut list is drawn;
3. an element whose backing field does not exist yet is not faked.

Each of those is the sort of rule a later, perfectly reasonable edit breaks —
one `background: #fff` in a hurry, one "just show it as connected", one `?? "No
preview yet"`. Nothing would fail, and the next design review would find it
three tickets later. So they are asserted here, against the two files this
ticket owns.

This is a static check, deliberately: it reads the shipped SCSS and OWL
template, not a rendered page. A rendered check needs a browser and a database,
which the Odoo runner does not have, and the rules above are true or false of
the source itself.

See `design/chat-inventory.md` for the cut list and the backing map.
"""

import os
import re

from odoo.modules.module import get_module_path
from odoo.tests import tagged
from odoo.tests.common import TransactionCase, new_test_user

# Paths inside the addon, relative to its root (see `_read`).
RAIL_SCSS = "static/src/scss/turnstone_chat.scss"
RAIL_XML = "static/src/xml/turnstone_chat.xml"
RAIL_JS = "static/src/js/turnstone_rail.js"


def _read(relative_path):
    """Read a file from this addon, by its path inside it.

    `get_module_path` rather than a path relative to the test file: the addon
    moves with `addons_path` (a worktree today, `/mnt/extra-addons` in the
    container), and a test that only works from one checkout is not a test.
    """
    module_path = get_module_path("turnstone_integration")
    assert module_path, "turnstone_integration is not on the addons path"
    path = os.path.join(module_path, *relative_path.split("/"))
    with open(path, encoding="utf-8") as handle:
        return handle.read()


def _strip_comments(source):
    """Drop `//` and `/* */` comments so prose about a thing is not the thing.

    Without this, the doc comment that *explains* why `#0f0f10` is only in the
    token block would itself trip the search for `#0f0f10`.
    """
    source = re.sub(r"/\*.*?\*/", "", source, flags=re.S)
    return re.sub(r"//[^\n]*", "", source)


# A colour, as opposed to a length or a token name.
COLOUR_LITERAL = re.compile(
    r"#[0-9a-fA-F]{3,8}\b"          # hex
    r"|\brgba?\("                    # rgb()/rgba()
    r"|\bhsla?\("                    # hsl()/hsla()
    # A keyword colour, but not the front half of one: `space-white` and
    # `white-space` are properties, not colours, so a trailing `-` disqualifies.
    r"|(?<![\w-])(?:white|black|silver|gray|grey|red|green|blue|yellow|orange|purple)\b(?!-)"
)


TOKEN_DECLARATION = re.compile(r"^--ts-([a-z0-9-]+)\s*:")


def _rail_rules(raw_scss):
    """The rail's own rules: the token block and everything after it.

    Split on the raw text, **before** comments are stripped — the split marker
    lives in a comment, and stripping first removes the thing being looked for.
    The conversation pane's rules (OTI-5874's file, restyled there) predate this
    ticket and still carry Bootstrap-era literals; they are not this ticket's to
    police, so they are cut here.
    """
    marker = "Everything below is the conversation pane"
    assert marker in raw_scss, "the rail/conversation split marker is gone"
    return raw_scss.split(marker)[0]


def _palettes(scss):
    """The palettes as `{token: value}`: the default, the OS-dark one, the forced ones.

    The declarations in each palette are written as one unbroken run, so a run
    of consecutive `--ts-*` lines is one palette.
    """
    palettes, current = [], {}
    for line in scss.split("\n"):
        stripped = line.strip()
        match = TOKEN_DECLARATION.match(stripped)
        if match:
            name, value = stripped.split(":", 1)
            current[name.strip()] = value.strip().rstrip(";")
        elif current:
            palettes.append(current)
            current = {}
    if current:
        palettes.append(current)
    return palettes


def _colour_tokens(palette):
    """The tokens in one palette that hold a colour.

    Parity is about colours: `--ts-font` and `--ts-rail-width` are layout, they
    are declared once with the default palette, and repeating them in three
    palettes to satisfy a test would be a worse file, not a safer one.
    """
    return {name for name, value in palette.items() if COLOUR_LITERAL.search(value)}


def _declared_tokens(scss):
    return set().union(*(set(p) for p in _palettes(scss)))


@tagged("post_install", "-at_install")
class TestSessionRailDesign(TransactionCase):
    """The rail's visual contract, asserted against the files it ships in."""

    def setUp(self):
        super().setUp()
        # Split first (the rail/conversation marker is a comment), then strip
        # comments from each half: prose about a colour is not a colour.
        raw_scss = _read(RAIL_SCSS)
        self.scss = _strip_comments(_rail_rules(raw_scss))
        self.raw_scss = raw_scss
        self.xml = _read(RAIL_XML)

    # -- acceptance criterion 4: light and dark render from variables only ---

    def test_every_colour_in_the_rail_is_a_custom_property(self):
        """No rule outside the token block names a colour.

        Any hard-coded colour is a theme that will be wrong in the other one:
        the light and dark palettes are the whole reason the tokens exist.
        """
        rail = self.scss
        offenders = []
        for number, line in enumerate(rail.split("\n"), 1):
            stripped = line.strip()
            # A token *definition* is where colours are allowed to be written.
            if stripped.startswith("--ts-"):
                continue
            match = COLOUR_LITERAL.search(stripped)
            if match:
                offenders.append(f"{number}: {stripped}")
        self.assertEqual(
            offenders,
            [],
            "colours outside the token block (use a var(--ts-*)):\n" + "\n".join(offenders),
        )

    def test_both_palettes_define_the_same_tokens(self):
        """A token present in one palette and missing from the other is a
        theme where that property silently inherits — usually to the wrong
        colour, and always only in one mode, which is the hardest kind of
        bug to see in review."""
        # Palettes by their size: a real palette declares every colour token,
        # the way the first one does. A short run of declarations is the
        # type-and-rhythm block, which is defined once on purpose.
        runs = [p for p in _palettes(self.scss) if p]
        biggest = max(len(_colour_tokens(p)) for p in runs)
        palettes = [p for p in runs if len(_colour_tokens(p)) == biggest]
        self.assertGreaterEqual(len(palettes), 2, "expected at least the light and dark palettes")
        first = _colour_tokens(palettes[0])
        for required in ("--ts-field", "--ts-prose", "--ts-ink", "--ts-amber", "--ts-accent"):
            self.assertIn(required, first)
        for index, palette in enumerate(palettes[1:], 1):
            names = _colour_tokens(palette)
            self.assertEqual(
                names,
                first,
                f"palette #{index} does not define the same colours as palette #0: "
                f"missing {sorted(first - names)}, extra {sorted(names - first)}",
            )

    def test_every_token_the_rail_reads_is_declared(self):
        """A `var(--ts-…)` with no declaration renders as nothing at all — a
        transparent button, an invisible hairline — and only in the theme that
        forgot it. Cheap to check, expensive to find by eye."""
        read = set(re.findall(r"var\((--ts-[a-z0-9-]+)", self.scss))
        self.assertTrue(read, "the rail reads no tokens at all")
        missing = read - _declared_tokens(self.scss)
        self.assertEqual(missing, set(), f"read but never declared: {sorted(missing)}")

    def test_the_mockups_own_values_are_the_ones_used(self):
        """The approved v4 values, verbatim: dark `#0f0f10` field with `#c9c9c9`
        prose, light `#f8f7f5` field with `#37342f` prose. A palette that drifts
        from the artifact is a different design, not a refactor."""
        for value in ("#0f0f10", "#c9c9c9", "#f8f7f5", "#37342f"):
            self.assertIn(value, self.scss, f"the v4 palette value {value} is gone")

    def test_dark_is_reachable_without_the_operating_system(self):
        """Dark is reachable, and the OS is not what reaches it.

        Odoo 19 ships `$enable-dark-mode: false` and never writes
        `data-bs-theme`, so the chat used to read `prefers-color-scheme` — the
        machine's preference, not the user's-in-Odoo — and a dark desktop got a
        dark rail inside light Odoo (OTI-5896 §1). The chat now sets
        `data-bs-theme` on its own root from `res.users.turnstone_chat_theme`,
        so the attribute block IS the dark rail, and the media query is gone.
        """
        self.assertIn('[data-bs-theme="dark"]', self.scss)
        self.assertIn('[data-bs-theme="light"]', self.scss)
        self.assertNotIn(
            "prefers-color-scheme",
            self.scss,
            "the OS preference must not decide the rail's palette again",
        )

    # -- acceptance criterion 3: nothing from the cut list -------------------

    def test_nothing_from_the_cut_list_is_drawn(self):
        """`design/chat-inventory.md`'s cut list, one assertion each.

        The 64px icon rail, the eight invented icons, Odoo's own navbar and
        breadcrumb drawn as ours, the search-row `···`, the `★`/`···`
        control-panel pills, the mic, the four-icon context strip, "See all
        scheduled tasks", and the suggestion chips — the single biggest
        invention in v3.
        """
        cut_list = {
            "icon rail": "o_ts_icon_rail",
            "breadcrumb": "o_control_panel",
            "suggestion chips": "o_ts_suggest",
            "mic": "fa-microphone",
            "Today/Yesterday panel": "o_ts_today_panel",
            "scheduled-tasks panel": "o_ts_scheduled",
        }
        found = {name: needle for name, needle in cut_list.items() if needle in self.xml}
        self.assertEqual(found, {}, f"cut-list elements drawn in the rail: {found}")
        self.assertNotIn("Connected", self.xml, "a connectivity claim no field backs")

    def test_no_headings_the_action_does_not_own(self):
        """The action declares no control panel, so a top bar of ours would be
        chrome we do not have. There is exactly one `<aside>` and no navbar."""
        self.assertNotIn("navbar", self.xml)
        self.assertEqual(self.xml.count("<aside"), 1)

    # -- acceptance criterion 2: controls wired to real fields --------------

    def test_an_unbacked_action_is_disabled_with_its_reason(self):
        """The sheet draws every option the mockup draws. The ones whose field
        the server does not send yet are disabled *and say so* — the alternative
        is a button that looks live and does nothing, which is worse than a
        missing one because it reads as a bug in the product."""
        for action in ("pin", "favourite", "archive", "newGroup"):
            self.assertIn(
                f"this.railActionAvailable('{action}', this.sheetRow)",
                self.xml,
                f"the {action} option is not gated on its backing field",
            )
        self.assertIn("this.railUnavailable(", self.xml)
        self.assertNotIn("t-att-disabled=\"false\"", self.xml)

    def test_the_filter_promises_only_what_it_does(self):
        """It matches fields already on the row. Words inside a conversation
        need transcript search, which is backend work — so the note says
        "titles only" rather than implying a full-text search.

        OTI-5876 made the note match the code: the field binds
        `railMatches` → `matchesTitleFilter`, whose reach is exercised in
        `test_chat_local_state`. What is asserted here is that the visible
        promise has not quietly narrowed back to a bare "titles only".
        """
        self.assertIn("Titles only", self.xml)
        self.assertIn("transcript search", self.xml)
        self.assertIn("never words inside a conversation", self.xml)
        # And the code has one definition, not a second copy growing here.
        self.assertIn("matchesTitleFilter(row, this.rail.filter)", _read(RAIL_JS))

    def test_the_recents_section_says_it_is_local_to_this_device(self):
        """The badge is the point of the section, not decoration: the ring is
        this browser's note and does not follow the user to another machine.
        A list drawn without saying so reads as "the server knows where I was",
        which is false until a preference row carries `last_opened_at`."""
        self.assertIn("local, this device", _read(RAIL_JS))
        # Drawn through the section's own note/footer, not hard-coded in the
        # template, so it disappears with the section it describes.
        self.assertIn('t-if="group.note"', self.xml)
        self.assertIn('t-if="group.footer"', self.xml)
        self.assertIn("not synced to your other devices", _read(RAIL_JS))

    def test_the_listing_window_is_stated_rather_than_papered_over(self):
        """`_session_list` sends 60 open + 20 closed and has no offset. A list
        that ends silently reads as "this is everything you have", which is
        false; the note names the limit and points at the Sessions app."""
        self.assertIn("60 most recent open conversations", self.xml)
        self.assertIn("20 most recent closed ones", self.xml)
        self.assertIn("this.openSessionsApp()", self.xml)

    # -- acceptance criterion 1: the structure the mockup draws -------------

    def test_the_rail_has_the_mockups_sections_in_the_mockups_order(self):
        """Recents / Pinned / Favourites / user groups / Everything else — the
        order is the design, and a section that renders in a different place is
        a different list."""
        js = _read(RAIL_JS)
        order = ['take("recents"', 'take("pinned"', 'take("favourites"', 'take(`group:${group.id}`', 'take("rest"']
        positions = [js.find(token) for token in order]
        self.assertNotIn(-1, positions, f"a section is missing: {list(zip(order, positions))}")
        self.assertEqual(positions, sorted(positions), "the sections are out of the mockup's order")

    def test_a_row_shows_what_the_payload_actually_carries(self):
        """Name, relative time from `last_activity`, agent · message count,
        preview and the waiting indicator — each one bound to its field, with
        the unbacked ones conditional rather than substituted.

        The name is bound through `this.railLabel(row)` rather than `row.name`
        (OTI-5902): the title slot applies the precedence user rename / adopted
        title → derived first-message label → placeholder, and `railRowLabel`
        is where that order lives. It still reads `row.name`, so this is the
        same binding with one documented step between the field and the text.
        """
        for binding in (
            "this.railLabel(row)",
            "this.timeFor(row)",       # last_activity (openedAt in Recents, OTI-5876)
            "row.agent_name",
            "this.countLabel(row)",    # message_count
            "this.previewFor(row)",    # preview, absent until it exists
            "row.has_pending_approval",
        ):
            self.assertIn(binding, self.xml, f"the row does not bind {binding}")

    def test_the_waiting_indicator_is_in_words_with_the_dot(self):
        """The mockup's plain-language version of the old `!` badge."""
        self.assertIn("Waiting for your go-ahead", self.xml)
        self.assertIn("o_ts_rail_waitdot", self.xml)

    def test_a_closed_row_is_dimmed_not_dropped(self):
        """Closed sessions stay listed — that is the listing contract (OTI-5742)
        — and are dimmed, which is what says "history" without hiding them."""
        self.assertIn("'o_ts_rail_row_closed': row.state === 'closed'", self.xml)
        self.assertIn("o_ts_rail_row_closed", self.scss)


@tagged("post_install", "-at_install")
class TestRelativeTime(TransactionCase):
    """The row's timestamp is derived client-side from `last_activity`, so the
    only thing to check here is that the field it reads is still in the payload.

    A `last_activity` that quietly left `_as_list_item()` would blank every
    timestamp at once, and nothing else would notice.
    """

    def test_the_list_row_still_carries_what_the_rail_reads(self):
        user = new_test_user(self.env, login="rail-reader", groups="base.group_user")
        connection = self.env["turnstone.connection"].create(
            {
                "name": "Rail test server",
                "base_url": "http://127.0.0.1:9",
                "api_token": "not-a-real-token",
            }
        )
        session = self.env["turnstone.session"].create(
            {
                "name": "A conversation",
                "connection_id": connection.id,
                "kind": "interactive",
                "state": "idle",
            }
        )
        row = session.with_user(user).sudo()._as_list_item(3)
        for key in ("name", "last_activity", "agent_name", "message_count", "has_pending_approval"):
            self.assertIn(key, row, f"_as_list_item() no longer carries {key}")
        self.assertEqual(row["message_count"], 3)
        self.assertIsInstance(row["last_activity"], str)
