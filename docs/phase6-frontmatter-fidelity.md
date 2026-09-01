# Phase 6 — v4 Frontmatter Fidelity + Contract-Regression + Knowledge Bar (Spec, changelog-ready)

Status: **SHIPPED (2026-08-31)** — all 13 verify gates green (91 pytest incl. the byte-stable
contract-regression fixture; gate-11 `--json` loop over all 21 commands live-clean on a fresh v4
store). Superseded-on-ship by the plan-changelog entry; kept as the design record. Scope shipped in
commits `d71f84a` (schema v4), `8cb7fbe` (write path), `b402838` (export determinism), `6995b0b`
(contract/self-description), `f5e6799` (contract-regression fixture) + `docs/phase6-knowledge-bar.md`.

Approved scope: v4 `pages.frontmatter` JSON column + alias-promotion knobs + **dropped-keys
removal** + full-suite + contract-regression fixture + knowledge-bar doc = the **hard cutover gate**
(v1 passes knowledge bar → gbrain stands down; cutover, not parallel run). `import-gbrain` RETIRED
2026-08-29 (md tree is a superset of the live gbrain DB — see `phase6-import-gbrain-scope` design
ref). Order is **5 → 6 → cutover**; Phase 4 `rag` is optional and independent, never on this path.

## 1. Locked decisions

1. **Generic preservation over whitelist (ratified 2026-08-29, re-affirmed).** Every frontmatter key
   `upsert_page` does not consume is preserved **verbatim** into the new `pages.frontmatter` JSON
   column. No per-key whitelist treadmill. Promote a key into a typed column only when a feature
   consumes it (tags/links were exactly that).
2. **JSON column, not `page_meta` table (ratified 2026-08-29).** Single-owner store; zero per-key
   SQL consumers exist; future per-key reads use `json_extract(frontmatter,'$.k')` — no schema change.
3. **D1 — alias promotion is CONSUME, never echo (ratified 2026-08-31, the lean option).** When a
   foreign alias key (e.g. `created_at`) promotes into typed `created`/`updated`, the alias key is
   **dropped** — it does NOT survive into the JSON remainder and is never re-emitted. Export always
   writes canonical `created:`/`updated:`. Rationale: the spelling cannot survive an export→import
   cycle anyway (irminsul writes canonical keys into the export file), so keeping it is storing
   self-deleting trivia; drop keeps export **byte-stable by construction** and the vault canonical.
   Zero value loss — only the alternate spelling is consumed. Also: the cutover vault spells dates
   canonically already (gbrain owns the md tree), so this decision only shapes future foreign files.
4. **D2 — `dropped` / `dropped_keys` REMOVED (ratified 2026-08-31).** Nothing is dropped anymore, so
   the report-only loss-reporting machinery is consumer-less → cut (YAGNI, user's standing rule).
   Replacements:
   - `put` output: `dropped_keys` **removed**; gains additive `frontmatter` (the stored remainder
     object for the written page, absent when empty).
   - `import` output: `dropped` **removed**; gains additive `frontmatter` (**per-file remainder
     list** `[{file, keys}]`, present only when non-empty — ratified 2026-08-31; real consumer =
     cutover dry-run audit, full per-file visibility via `--dry-run`).
   - `get` output: gains additive `frontmatter` (the stored remainder object, absent when empty) —
     flows automatically since `get` emits `dict(row)`.
   - `export` output: unchanged (`{ok, exported, dir}`) — the remainder travels inside the files.
5. **Alias knob defaults (locked; conservative, no `date`).**
   ```toml
   frontmatter.created_aliases = ["created_at", "created_on", "creation_date"]
   frontmatter.updated_aliases = ["updated_at", "updated_on", "modified", "lastmod"]
   ```
   `date` is deliberately **excluded** from created_aliases (publish-date ambiguity in many tools).
   The JSON remainder preserves any of them either way; aliases only matter for sorting by the typed
   `created` across mixed-source files. Stored value is NEVER replaced by `now` when an alias or
   canonical key is present (pre-promotion fallback logic unchanged). Gate 12 scans the vault before
   cutover to confirm no wrong-promotion fires on real data.
6. **Fidelity ceiling (stated honestly in the spec):** fidelity = *flat-parser* fidelity. The parser
   handles `key: value` scalars and flat `- item` lists only; nested YAML still fails open (existing
   pitfall 4, unchanged, out of scope). "Verbatim" means verbatim at the parser's fidelity — the JSON
   column never contains more structure than the parser produced.

## 2. Pipeline (import / put, per file — code-trace)

```python
meta, body = parse_frontmatter(text)

# 1. CANONICAL (existing, unchanged) + ALIAS PROMOTION (new, consume-style)
created = meta.get("created") or first_of(meta, resolve("frontmatter.created_aliases"))
updated = meta.get("updated") or first_of(meta, resolve("frontmatter.updated_aliases"))
type    = meta.get("type", "note");   title = meta.get("title")
tags    = meta.get("tags") or [];     links = coerce_list(meta.get("links"))

# 2. FALLBACK (existing): created/updated = now when nothing matched

# 3. REMAINDER -> JSON column (D1: aliases_used excluded from the remainder)
frontmatter = {k: v for k, v in meta.items()
               if k not in FRONTMATTER_KEYS and k not in aliases_used}

pages.upsert_page(conn, slug, body, ..., frontmatter=frontmatter or None)
```

`first_of` = first alias key actually present in `meta`, in knob-list order. `FRONTMATTER_KEYS`
stays `{type, title, created, updated, tags, links}` (unchanged — no per-key whitelist growth).

## 3. Contract impact (frozen irminsul-io v1 absorbs additive optional fields)

| command | today | v4 |
|---|---|---|
| `put` | `…, dropped_keys?` | remove `dropped_keys`; add `frontmatter?` (remainder object, absent when empty) |
| `get` | `{slug, type, title, created, updated, deleted_at, content}` | add `frontmatter?` (remainder object, absent when empty) |
| `import` | `…, dropped?` | remove `dropped`; add `frontmatter` (`[{file, keys}]` remainder list, present only when non-empty) |
| `export` | `{ok, exported, dir}` | unchanged (remainder emitted into files, §4) |

- `CONTRACT.md` command table updated in the same change; `help`/`schema <cmd>` self-description
  blocks updated in the same commit (the contract is self-describing — schema blocks must not drift).
- `AGENT_GUIDE.md` refreshed only if contract text drifts; `integrations/*.json` regenerated from
  CONTRACT. **Known pre-existing drift, pinned as-is:** `get` actually emits `id` (via `dict(row)`)
  beyond the documented shape — the contract-regression fixture pins ACTUAL bytes, so this is
  captured, not hidden.

## 4. Export representation (byte-stability rule)

- The DB column is JSON truth; the md file is the human/import view (layer model: tree is an export
  byproduct). Export writes the canonical block via existing `build_frontmatter`, THEN the remainder
  in **sorted-key order**, flattening to parser fidelity:
  - scalar value → `key: value`
  - list value → `key:` + `  - item` lines
- Determinism: emit `sorted(fm.keys())`; the JSON column is written with `json.dumps(fm,
  sort_keys=True)`. Export→import→export is a **fixpoint including foreign keys** (parser
  reconstructs the same flat meta → same column JSON → same file). Byte-stable transcript gate = §6.

## 5. Schema / migration facts (additive + lossless)

- v4 delta (new `MIGRATIONS[4]`): `ALTER TABLE pages ADD COLUMN frontmatter text` — additive column,
  no vec0 touch, no meta/data rewrite → **NO re-embed, NO re-encode**. Follows the `faf8fbb` rule
  (vec0 loaded before migrate — unchanged; v4 never touches vec0).
- `schema.sql` (FROM-EMPTY) gains the column + `PRAGMA user_version = 4`; `db.py`
  `SCHEMA_VERSION` 3 → 4.
- Real `~/.irminsul/irminsul.db` is v3 green — **`backup` first**, then migrate on next open.
  Every command auto-migrates; `backup`/`recover` keep version fidelity (unchanged).

## 6. Verify gates (each must pass green)

1. Fresh `init` → schema v4, `pages` carries `frontmatter`, doctor `ok:true`.
2. v3→v4 migration on a POPULATED store: data preserved, `embed_model` untouched, no vec0 DROP
   (assert `stale_embeds` unchanged), doctor green.
3. Import a file with `created_at` + `captured_at` + `status` frontmatter → `created` promoted from
   `created_at`; `created_at` NOT in stored `frontmatter` (D1 consume); `captured_at`/`status`
   present verbatim; output `frontmatter` includes that file with its preserved keys.
4. `put` (stdin + `--file`) with unknown frontmatter keys → output has NO `dropped_keys`, HAS
   `frontmatter`; value round-trips via `get`.
5. `get` returns stored `frontmatter` when present; absent when none (additive-quiet).
6. Export→import→export fixpoint: byte-identical output, foreign keys included; two consecutive
   exports byte-identical (determinism).
7. Shuffle the frontmatter file's key order → stored JSON identical (`sort_keys`) → export bytes
   identical. (Determinism proof.)
8. Config: alias knobs resolve via `IRMINSUL_FRONTMATTER_CREATED_ALIASES` env, `config.toml`, and
   DEFAULTS; empty list → no promotion, keys preserved in remainder.
9. No alias → foreign date value is NEVER silently replaced by `now` when a real date exists
   (pre-promotion fallback guard retained).
10. `help`/`schema` self-description match the new put/get/import/export shapes (contract
    self-describing, no drift).
11. `--json` loop over every command on a seeded store → clean parse, exit codes 0/1/2 as
    documented (extended to include `frontmatter` on put/get/import).
12. Vault alias scan (cutover prep): histogram of frontmatter keys across `~/projects/brain`
    confirms no `date`/`created_*` collision and zero wrong-promotion on real data. (Bounded scan;
    the 156-file one-shot shell loop times out — run as a small script with a timeout.)
13. Contract-regression: `examples/` deterministically-seeded store + pinned transcript JSON
    byte-stable across runs; fixture pins the NEW v4 shape **once**, after v4 lands (§7).

## 7. Contract-regression fixture (`examples/` — does not exist yet)

- Deterministically-seeded store (fixed slugs/bodies incl. every frontmatter shape: canonical,
  aliases, foreign/unknown keys, list-valued) + a pinned transcript JSON capturing the byte-exact
  stdout of a curated command set (`--json`) as the contract oracle.
- **Timing rule (no re-pin churn):** build v4 → pin once → knowledge bar. Never pin before the v4
  output shape is final. `get`'s existing `id` emission is pinned as-is (§3).
- The fixture is theory of "byte-stable export": a shape change now FAILS CI instead of silently
  drifting the contract. Run in CI (`pytest` + a `--update-fixture` escape hatch for intentional
  re-pins).

## 8. Knowledge-bar doc (last gate before cutover)

Repo `docs/phase6-knowledge-bar.md` (or plan-referenced path). Contents:
end-to-end pipeline walkthrough (put→chunk→embed→search→graph→export→import, incl. the v4 fidelity
path), whiteboard test (draw schema/flow from memory, defend each edge), and decision defense for:
SQLite single-file + vec0 + FTS5 triggers; slug-keyed identity; namespace allowlist; CLI-only/zero
sockets + env-only secrets; the **two-version firewall** (irminsul-io v1 contract vs DB
`user_version`); and the v4 fidelity decisions (generic preservation, alias-consume, dropped-keys
removal). Defensible line: *"promote on consumer, consume the key, export canonical — byte-stable by
construction."*

## 9. Cutover checklist (goes in the plan changelog on ship)

1. **`gbrain export` the live DB to the vault/a backup FIRST** (recoverable source regardless of
   tree/DB drift before gbrain stands down).
2. Dry-run `irminsul import ~/projects/brain --dry-run` → real error/namespace/size inventory
   (this is where gate 12's vault scan feeds in).
3. Real one-time migration: `irminsul import ~/projects/brain` → `embed --stale` (batch economics:
   full vault ≈ 12 requests at 64/call, NOT per-page 150 — that's why the no-embed/`--stale` order
   exists).
4. Verify: doctor green, search/`graph` spot-checks, knowledge bar PASSED (gbrain stays live until
   this passes).
5. Stand gbrain down. Cutover, not parallel run.

## 10. Ship verification (2026-08-31)

| gate | result |
|---|---|
| 1 fresh init v4 | test ✓ |
| 2 v3→v4 populated, no re-embed | test ✓ (aditive ADD COLUMN proven, no vec0 DROP) |
| 3 import promotion/consume/remainder + per-file list | tests + fixture ✓ |
| 4 put: no dropped_keys, frontmatter | tests + fixture ✓ |
| 5 get: frontmatter, absent-when-none | tests + fixture ✓ |
| 6 export→import→export byte-fixpoint | test ✓ |
| 7 source key-order determinism | test ✓ |
| 8 alias knobs resolution (env/empty) | test ✓ |
| 9 real date never replaced by now | design + existing first-write-wins tests ✓ |
| 10 self-description matches shapes | live `schema put --json` ✓ |
| 11 `--json` loop, every command | live 21 commands exit 0 + parseable ✓ |
| 12 vault scan | 159 md, no alias collision; `date:` only in handoffs/writing ✓ |
| 13 fixture byte-stable across runs | verified x2 ✓ |

Numbers: **91 pytest green**; tree clean; vault harvest preserved verbatim: `captured_at` 124,
`captured_via` 125, `validate` 137, `status` 13, `source_kind` 12, `ingested_*` 12.
