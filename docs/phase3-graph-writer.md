# Phase 3 — Graph Writer Spec (changelog-ready)

Status: **SHIPPED (2026-08-28)** — all 9 verify gates green (44 pytest). Superseded-on-ship by the plan changelog `*2026-08-28 (2)*` entry; kept as the design record.
Approved scope (2026-08-28) — body wikilinks + frontmatter links + hybrid `updated`.
Edge model: **page-granular relationship, ONE row per (src_page → dst_slug)** (decision 2026-08-28).

## 1. Locked decisions

- **Sources (both, independent, merged at write):**
  1. Body inline `[[wikilink]]` — regex `\[\[([^\]\|\n]+)\]\]` over **every chunk** of the page at re-chunk time → **distinct dst_slug set per page**. Cross-chunk `[[` spanning a 600-char boundary is a documented limitation (overlap 60 narrows it); re-captured on next put.
  2. Frontmatter `links:` — flat `- item` list form ONLY (inline arrays `links: [a, b]` mis-parse under the flat-subset parser → rejected & surfaced, never silently stored).
  - Neither source is derived from the other — they OVERLAP. Declared-only links (header, no `[[...]]` inline) must survive; body-only links must survive.
- **One row per relationship:** dedupe at the (src_page, dst_slug) level, with `via` recording which source(s) produced it. Overlapping declarations merge into ONE row `via='body,frontmatter'`.
- **Page-granular, not chunk-granular:** `src_page_id` anchors links. Chunk-level provenance has NO consumer in v1 (graph is page→page; search locates chunks by query, never by link). Section-level backlinks would be a future v4 re-add — explicit non-goal now. This also eliminates the chunk-id-reuse orphan class entirely (simpler, stricter armor).
- **Dangling links:** stored raw, never filtered. `doctor` gains informational `dangling_links` count (live reads, doesn't fail `ok`).
- **kind:** single `'wikilink'` for both sources (column kept, reserved; no taxonomy now).
- **Derive, don't sync:** links are a pure function of `content_md` + frontmatter at put time. Full delete+reinsert of the page's edges on every put. Never hand-edited.
- **`updated` hybrid (B1):** honor frontmatter `updated` (promote into FRONTMATTER_KEYS) with never-rewind guard: `max(existing, incoming)` on update, `incoming` on create, `now` when absent. Stdin puts (no frontmatter) stamp `now`.

## 2. Edge model — page-granular relationship (FINAL)

```sql
create table links (
  src_page_id integer                  NOT NULL,
  dst_slug     text                    NOT NULL,
  kind         text  NOT NULL default 'wikilink',
  via          text  NOT NULL default 'body',   -- 'body' | 'frontmatter' | 'body,frontmatter'
  primary key (src_page_id, dst_slug, kind)
);
```

- Body wikilinks → `src_page_id = page`, `via='body'`. Frontmatter links → same anchor, `via='frontmatter'`.
- Merge: `INSERT ... ON CONFLICT(src_page_id, dst_slug, kind) DO UPDATE SET via = <union>`.
- **v3 migration = DROP TABLE links + CREATE (above) — lossless because the table is EMPTY** (armor shipped on empty; provably safe, same rule as before). **Does NOT touch vec0 → no full re-embed burn.**
- Fresh stores get the shape directly in `schema.sql`. `meta.embed_model` untouched.
- PK is the dedupe mechanism — graph output needs no post-hoc collapse.

### Armor (simpler than chunk model — no chunk-id-reuse trap)

- `_delete_chunks` / re-put: `DELETE FROM links WHERE src_page_id = ?` — single sweep, then reinsert (old declared + body edges all replaced).
- `_hard_delete` / prune: `DELETE FROM links WHERE src_page_id = ? OR dst_slug = ?` (slug read before the page row dies).
- Soft-delete still cleans NOTHING (restore keeps edges) — unchanged rule.
- Tests: `test_reput_replaces_all_page_edges`, `test_hard_delete_cleans_incoming_and_outgoing`, `test_restore_keeps_edges`.

## 3. Writer pipeline (hooks into existing funnel)

```
_replace_chunks(page_id, content_md):
  _delete_chunks(page_id)
    - delete chunk_embeddings (explicit)
    - delete links  WHERE src_page_id = ?        [single sweep]
    - delete chunks (FTS auto via trigger)
  insert new chunks (embed_model NULL)
  [NEW] body: for each new chunk, regex [[...]] -> collect distinct dsts for page
  [NEW] frontmatter: meta['links'] -> distinct dsts for page
  [NEW] upsert one rows per dst:
        INSERT INTO links(src_page_id, dst_slug, kind, via)
        VALUES (?, ?, 'wikilink', 'body'|'frontmatter')
        ON CONFLICT(src_page_id, dst_slug, kind) DO UPDATE SET via = <pair union>
```

All writes through `upsert_page` funnel (single-sink rule) — no raw-SQL link inserts anywhere.

`dst_slug` normalization: same `validate_slug` rules as pages (segment whitelist); brackets/pipes stripped by regex; whitespace trimmed; case lowered. A target failing validation is reported, not stored.

## 4. Graph command (CONTRACT.md addition)

```
irminsul graph <slug> --json
{ "slug": "...", "exists": true,
  "outgoing": [{ "dst_slug": "...", "kind": "wikilink", "via": "body"|"frontmatter"|"body,frontmatter" }],
  "incoming": [{ "src_slug": "..." }] }
```

- Outgoing = `SELECT dst_slug, kind, via FROM links WHERE src_page_id = ?` — one row per relationship already (PK).
- Incoming = distinct `src_slug` from `links.dst_slug = <slug>` (join to pages for slug, excluding soft-deleted src pages).
- Nonexistent slug → `exists: false`, empty lists. Exit 0 (valid query); unknown-namespace slug → exit 1.

## 5. `updated` hybrid details

- `FRONTMATTER_KEYS = {type, title, created, updated, tags}` (gain `updated`; stops reporting as dropped).
- `upsert_page(..., updated=None, ...)`: create → `updated = incoming or now`; update → `updated = max(existing, incoming or existing)` (never rewind); stdin (no frontmatter) → `now`.
- Export already writes `updated` (`build_frontmatter`) — now it round-trips.
- Tests: `test_import_honors_updated`, `test_older_file_does_not_rewind_updated`, `test_put_without_frontmatter_stamps_now`.

## 6. Polish item pulled in (named inconsistently today)

`warnings[].leg` uses `"vec"` in `search.py:94` but `"embed"` in `cli.py:327`. Normalize vocabulary to coverage legs: vector-leg provider failures become `"vector"` — consumers see `hybrid|keyword|vector` consistently. Asserted in contract-regression later.

## 7. Verify gates (each must pass green)

1. `a.md` with `[[b]]` in body → `graph a` → outgoing contains b (`via: body`).
2. Same page + `links:\n  - c` → outgoing contains c (`via: frontmatter`).
3. Page declares `[[b]]` AND `links: [b]` → **one** row for b, `via: body,frontmatter`.
4. Declared-only link (header, no inline) → survives in table (`via: frontmatter`). ← the loss case must NOT regress.
5. Dangling `[[missing]]` → edge stored; `doctor.dangling_links` counts it; `graph` lists it.
6. Re-put with edited links → old edges gone, new present (both sources, merged).
7. Soft-delete → restore → edges intact (armor rule holds).
8. Prune → no `dst_slug` dangling into dead page, page's outgoing gone.
9. `export → import` round-trip: `updated` preserved on a fresh store; old file re-imported over newer row does NOT rewind.

## 8. Migration note (for the plan changelog)

v3 = DROP+CREATE `links` (new page-granular shape + PK). Lossless (table empty). NO vec0 touch → no re-embed. Real store currently v2 + empty links → free to move when code lands. Follows `faf8fbb` rule: vec0 loaded before migrate (unchanged).
