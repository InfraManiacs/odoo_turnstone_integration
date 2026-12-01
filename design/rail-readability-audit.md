# Session rail readability audit (OTI-5905)

**Date:** 2026-12-01 · **Revision audited:** `release/automation` @ `cbae1b4`
**Source:** `addons/turnstone_integration/static/src/scss/turnstone_chat.scss` (all line numbers are this revision) · computed values from the live dev stack (`scripts/dev-up.sh`, http://localhost:8169, oti-admin) — raw dump in `design/screenshots-5905/computed.json`.
**Before screenshots:** `design/screenshots-5905/before-{1440,390}-{light,dark}.png` — the seeded rail, 7 rows.

The owner, verbatim: *"i still feel like the left hand bar is hard to read and search i think the text sizing is just maybe off here and padding and what not its confusing to look at and i think thats almost all a visual issue."*

**Verdict up front: the owner is right, and it is the type scale, not the padding.** The rail carries **nine distinct type sizes** in a 400px column, four of them inside one row, three of them separated by only 1.5px; and everything except the name and preview sits on `--ts-faint`, which **fails WCAG AA in both themes**. The padding rhythm (11px rows, 0px gaps) is defensible once the type inside each row is ranked.

---

## 1. Measured values

All values confirmed against the live DOM, not just the stylesheet. (The DOM was measured in dark mode; the light numbers are the same declarations — the tokens, not the sizes, change per theme.)

### Type

| Element | SCSS rule | Font size | Line height | Weight | Colour token |
|---|---|---|---|---|---|
| Rail title | `.o_ts_rail_title` L156–167 | 17px | 1.3 (22.1px) | 600 | `--ts-ink` |
| Row name | `.o_ts_rail_name` L373–383 | 14.5px | 1.4 (20.3px) | 500 | `--ts-ink` |
| Filter input text | `.o_ts_rail_filter input` L230–248 | 13.5px | 20.25px | 400 | `--ts-ink` |
| Preview | `.o_ts_rail_preview` L404–415 | 13px | 1.45 (18.85px) | 400 | `--ts-prose-dim` |
| Glyph letter | `.o_ts_rail_glyph` L337–350 | 13px | — | 500 | `--ts-prose-dim` |
| Time | `.o_ts_rail_time` L397–403 | 12px | 18px | 400 | `--ts-faint` |
| Meta (agent · messages) | `.o_ts_rail_meta` L416–424 | 11.5px | 1.4 (16.1px) | 400 | `--ts-faint` |
| Waiting line | `.o_ts_rail_waiting` L439–447 | 12px | 1.4 (16.8px) | 400 | `--ts-amber` |
| Group label | `.o_ts_rail_group_label` L267–277 | 11.5px, uppercase, +0.08em | 17.25px | 500 | `--ts-faint` |
| Filter note | `.o_ts_rail_filter_note` L251–256 | 11px | 1.5 (16.5px) | 400 | `--ts-faint` |
| Sub marker (↳) | `.o_ts_rail_sub` L384–388 | 10px | 10px | 400 | `--ts-faint` |

Plus `.o_ts_rail_tag` at **9.5px** (L294–303) and `.o_ts_rail_pill` at **10px** (L426–432).

**Distinct sizes in the rail: 9 — {17, 14.5, 13.5, 13, 12, 11.5, 11, 10, 9.5}px.** Four of them live inside a single row (14.5 / 13 / 12 / 11.5). Is that defensible? **No.** A size step of less than ~1.5–2px at these sizes is below the threshold at which the eye reliably ranks: name→preview is 1.5px, preview→time is 1px, time→meta is 0.5px, meta→group label is 0px. The result is exactly what the owner described — the list reads as *texture*, not hierarchy.

### Spacing

| What | Rule | Value |
|---|---|---|
| Rail width | `--ts-rail-width` L53, `.o_ts_rail` L131 | 400px (min 280px; 100% ≤760px, L2077–2082) |
| Row padding | `.o_ts_rail_row` L307–318 | **11px vertical / 10px horizontal**, radius 14px |
| Gap between rows | — | **0px** (measured in DOM: `[0, 0, 0]`; rows touch edge to edge) |
| Body gutter | `.o_ts_rail_body` L260–265 | 8px L/R, 2px top |
| Group label padding | L271 | 16px top / 6px bottom / 10px sides |
| Preview offset under name | `.o_ts_rail_preview` L407 | 1px |
| Meta offset under preview | `.o_ts_rail_meta` L420 | 3px |
| Row interior | name line 20.3px + 1px + preview 18.85px + 3px + meta 16.1px + 22px padding ≈ **81px** (4-line rows); name+preview+meta rows ≈ 81px, name+preview rows ≈ 62px |

### The filter

| What | Rule | Value |
|---|---|---|
| Height | `.o_ts_rail_filter` L215 | **38px**, pill radius, 1px `--ts-rule` border |
| Input text | L238 | 13.5px `--ts-ink` |
| Placeholder | L242–244 | `--ts-faint` → **2.88:1 dark / 2.55:1 light — fails AA** |
| Note under it | L251–256 | 11px, `--ts-faint`, three lines of disclaimer |

The magnifier + pill shape do read as a filter — the affordance is fine. What undermines it is the 54px-tall block of 11px grey disclaimer text directly beneath it (`.o_ts_rail_filter_note`), which is the largest text mass in the rail head and the lowest-contrast one: the rail's search area opens with a wall of apology.

---

## 2. WCAG contrast results

Computed with the WCAG 2.x relative-luminance formula against the rail surface (`--ts-field`) and the hover/active surface (`--ts-surface`), for both token blocks (L26–46 light, L55–74 dark).

| Text | Tokens (light / dark) | Light | Dark | AA body 4.5:1 | AA large 3:1 |
|---|---|---|---|---|---|
| Name 14.5/500 | ink / field | **16.25:1** | **17.12:1** | ✅ | ✅ |
| Preview 13 | prose-dim / field | **5.03:1** | **5.94:1** | ✅ | ✅ |
| Preview on hover | prose-dim / surface | 5.39:1 | 5.61:1 | ✅ | ✅ |
| Time 12 | faint / field | **2.55:1** | **2.88:1** | ❌ | ❌ |
| Meta 11.5 | faint / field | **2.55:1** | **2.88:1** | ❌ | ❌ |
| Meta on hover | faint / surface | 2.73:1 | 2.72:1 | ❌ | ❌ |
| Group label 11.5 | faint / field | **2.55:1** | **2.88:1** | ❌ | ❌ |
| Filter note 11 | faint / field | 2.55:1 | 2.88:1 | ❌ | ❌ |
| Filter placeholder 13.5 | faint / field | 2.55:1 | 2.88:1 | ❌ | ❌ |
| Waiting 12 | amber / field | 4.30:1 light ❌ | 8.84:1 dark ✅ | light fails | — |

**Every informational line except the name and preview fails AA in both themes.** Six distinct elements rely on `--ts-faint`. Even read as "incidental" text under SC 1.4.3, 11–12px timestamps and agent names a user is asked to scan and search by are not incidental — they are the search targets. This is the audit's hardest finding: it is not an aesthetic judgement.

---

## 3. Findings against the manager's hypotheses

**H1 — too many near-identical type sizes: CONFIRMED.**
Nine sizes; four in one row; the ranking steps (1.5px, 1px, 0.5px) are all sub-perceptual. `.o_ts_rail_name` L377 (14.5px) vs `.o_ts_rail_preview` L409 (13px) is the worst case: same x-position, same full measure, nearly same size, different greys — the eye cannot tell which line is the title without reading the words. This is the single largest cause of "confusing to look at".

**H2 — preview and meta competing: CONFIRMED.**
13px (L409) vs 11.5px (L422) — a 1.5px step at small size, and the meta is *also* where the agent name lives, which is a primary search key. Two near-identical grey lines stacked 3px apart (L407, L420).

**H3 — muted meta/time failing contrast: CONFIRMED, worse than suspected.**
2.55:1 light / 2.88:1 dark on `--ts-field`; group labels, filter note, placeholder, time, meta, sub-marker all fail. Section 2.

**H4 — rows reading as one continuous block: PARTIALLY CONFIRMED.**
Rows have 0px between them and 11px vertical padding (L312), so separation comes only from the 14px-radius hover fill (L320–324) and the intra-row line spacing. BUT the fix is not more chrome or much more space: the internal line gaps (1px and 3px, L407/L420) are smaller than the inter-row gap (22px of padding + group rhythm), so once the *type* is ranked the rows resolve visually. Padding is the secondary lever. Recommend: keep 0px gap, raise vertical padding 11→12px, and let the group label's 16px top carry section separation.

**H5 — uppercase 11.5px group labels reading as noise: CONFIRMED on contrast, REFUTED on structure.**
The uppercase +0.08em treatment at 500 weight (L273–276) is doing the right job — it reads as a section header in the screenshots. The problem is only that it sits at 2.55:1/2.88:1, i.e. the structure is drawn in a colour the eye discounts. Fix the colour, keep the treatment.

**H6 — fixed 400px unbalancing rows: REFUTED.**
At 400px the name column after glyph, gaps and end column is ~290px: seeded names truncate only at ~34+ characters ("Crash-looping pods and a new vend…" in the screenshots), and the preview is clamped to one line (L411–414), so rows hold a consistent 3–4 line profile. The visible imbalance in the screenshots comes from H1, not the width. **Do not change `--ts-rail-width`** — 400px is a deliberate reading measure for previews and the phone already gets 100%.

**Additional finding — the filter note (not in the hypotheses).**
`.o_ts_rail_filter_note` (L251–256) renders three lines of 11px text at 2.55:1 directly under the filter — the weakest, biggest text block in the head, positioned exactly where the owner's eye lands when they say "hard to … search". The disclaimer itself is honest and should stay; its *permanent full-strength presence* is the problem. Recommend 11→12px on the mid-step colour (below), and it may shrink to one line ("Titles only — transcript search is separate") with the full text behind the note's existing affordance.

**Additional finding — light-mode amber.**
`--ts-amber #a06a08` (L40) on `--ts-field` is 4.30:1 — fails AA for the 12px "Waiting for your go-ahead" line (L439–447), the one line in the rail that most demands attention. Dark-mode amber is 8.84:1, fine.

---

## 4. Proposed fix — a three-step type scale and a spacing rhythm

Everything below is a change to `turnstone_chat.scss` token and size declarations only. No DOM, no borders, no dividers.

### The type scale — three body steps, not nine

| Step | Size | Used for | Weight / colour |
|---|---|---|---|
| **Primary** | 14.5px (keep) | row name | 500, `--ts-ink` — unchanged |
| **Secondary** | 13px (keep) | preview; **time moves here** | 400 |
| **Caption** | 12px | meta, group label, filter note, waiting, sub, tags, pills | 400 |

Consolidations (each maps nine sizes onto three):

- `.o_ts_rail_time` 12→**13px** (L400). The time is the third most-scanned thing on a row; at 12px/2.55:1 it is currently invisible. Same size as the preview, ranked by colour and position (end column), not by a 1px size whisper.
- `.o_ts_rail_meta` 11.5→**12px** (L422). Meta and group label share the caption step.
- `.o_ts_rail_group_label` stays **11.5px nominal** but moves colour (below); if it must join the scale exactly, 12px with letter-spacing 0.06em reads identically. Keep uppercase.
- `.o_ts_rail_filter_note` 11→**12px** (L254).
- `.o_ts_rail_tag` 9.5→**10px** (L299) and `.o_ts_rail_pill` stays **10px** (L430): micro-labels converge on one size. 9.5px is illegible on purpose only for things nobody reads; the tag carries state ("CLOSED").
- `.o_ts_rail_sub` stays 10px (L387) — it is a 1-character marker, not text.
- Glyph (13px) and title (17px) unchanged.

Result: **three readable steps {14.5, 13, 12}** (ratio ≈ 1.15 and 1.08 — modest, but each step is *also* separated by colour and weight, which is what carries the ranking) plus {17} for the head and {10} for true micro-labels. From nine sizes to four functional ones.

### The colour ranking — `--ts-faint` retires from text

Introduce one mid token between `prose-dim` and `faint`, and re-colour:

| Token | Light | Dark | On field | On hover surface | Replaces |
|---|---|---|---|---|---|
| `--ts-prose-dim` (keep) | #6d6a64 | #8f8f92 | 5.03 / 5.94 | 5.39 / 5.61 | preview — unchanged |
| **`--ts-mid` (new)** | **#756f67** | **#7f7f85** | **4.64 / 4.81** ✅ | **4.97 / 4.54** ✅ | meta, time, group label, filter note, placeholder, tag |
| `--ts-faint` | #a09c95 | #5c5c60 | 2.55 / 2.88 | — | icons, rules, disabled hints, `.o_ts_rail_sep` — **no more paragraph text** |

Both new values pass AA 4.5:1 on the field *and* on the hover/active surface, in both themes — so the meta line stays legal when a row is hovered or open. The ranking is then: **ink (16:1) → prose-dim (5:1) → mid (4.7:1)**, three separable greys, all legal.

Amber for the waiting line: light `--ts-amber` #a06a08 → **#8f5f07** (5.15:1 ✅); dark unchanged.

### The spacing rhythm

- Row padding 11px→**12px** vertical (L312); gap stays **0**. Do not add dividers or margins between rows.
- Group label padding 16px→**18px** top (L271): sections get air from rhythm, not from rules.
- Intra-row: preview `margin-top` 1→**2px** (L407), meta `margin-top` 3→**4px** (L420) — the gaps inside a row should still read as one unit (≤4px) against the 24px that separates rows.
- Everything else (body gutter 8px, head padding, 14px radius, 400px width) unchanged.

The rhythm rule to state in the file: **inside a row ≤4px, between rows 24px, between sections 42px (18+6+18)** — a 1:6:10 vertical rhythm.

---

## 5. What NOT to change

- **No borders or dividers between rows.** The quiet low-chrome character is the product's feature. Scannability comes from the ink→dim→mid ranking and the 1:6:10 rhythm above, not decoration. If rows still blur after the type fix, the next lever is +2px row gap, never a hairline.
- **The 400px width, the 14px radius, the hover-fill row model, the pill filter** — all confirmed working in the screenshots; H6 refuted.
- **The uppercase group-label treatment** — structure is fine; only its colour was failing.
- **The filter's shape, size and note's *content*** — the disclaimer is honest and stays; only its size and colour move.
- **The breathing dot and the amber accent** — the one motion and the one warm colour are the identity. (Light amber just needs its AA pass.)
- **The conversation pane** — out of scope; nothing above touches it.

## 6. Suggested follow-up

One implementation ticket: apply section 4 to `turnstone_chat.scss` (one token block addition, ~12 declarations changed), then re-shoot the same four screenshots for the after record. Nothing else in the app consumes `--ts-faint` as paragraph text outside the rail and the conversation pane's quiet lines (`.o_ts_head_meta` L793, `.o_ts_composer_note` L1123, `.o_ts_links` L1116), which the implementer should sweep in the same pass for the same reason.
