# Irminsul — Knowledge Bar (Phase 6 / irminsul-io v1)

The study deck + answer key for the whiteboard test. This is the **last gate before cutover**:
you clear it when you can (a) draw the full pipeline and schema from memory and (b) defend every
decision below. The plan/storage spec is `docs/phase6-frontmatter-fidelity.md`; the frozen byte
promise is `CONTRACT.md`. If a claim here and the code disagree, the code wins — correct this doc.

## 1. The two-version firewall (say this first)

- **irminsul-io v1** = the frozen CLI byte contract (CONTRACT.md): `--json` stdout only, errors to
  stderr, exit 0/1/2, self-describing (`help`/`schema`/`config` run with NO store). Additive
  optional fields are absorbed; existing fields never rename.
- **DB `user_version`** (now 4) = internal storage schema, managed by the incremental `MIGRATIONS`
  dict in `db.py`. `schema.sql` is the FROM-EMPTY definition only — never re-run on an existing store.
- The firewall: **a schema migration must NOT bump the contract.** These axes are deliberately
  independent. Why: agents parse the contract; storage internals are ours to evolve.

## 2. Data model (draw from memory)

Single SQLite file `~/.irminsul/irminsul.db` (WAL, foreign_keys=ON, busy_timeout). Tables:

| table | purpose | key facts |
|---|---|---|
| `pages` | content truth | `slug` unique = identity; `content_md` = source of truth body; `created` first-write-wins; `updated` never-rewind `max(existing,incoming)`; `deleted_at` soft-delete; `frontmatter` (v4) JSON remainder of non-consumed keys |
| `chunks` | derived slices | 600/60 size/overlap, rebuilt on every put; `embed_model` tag (NULL/unembedded) |
| `chunks_fts` | keyword index | FTS5 **external-content** on `chunks`; owned by triggers `chunks_ai/ad/au` (never hand-written) |
| `chunk_embeddings` | vector index | sqlite-vec `vec0 float[1024]`; **app-owned** (no UPDATE — recompute = delete+insert) |
| `links` | page→slug relationship edges | PK `(src_page_id, dst_slug, kind)`, one row per pair, `via = body\|frontmatter\|body,frontmatter`; no chunk anchoring |
| `tags` | normalized lowercased tags | |
| `meta` | runtime facts ONLY | `schema_version`, `embed_model` — never user knobs (those live in `~/.irminsul/config.toml`) |

**Integrity asymmetry (defend this):** FTS is sync-by-construction (triggers, free/local) while vec0
is app-owned (paid network calls — must never block/roll back a prose write). Same category
(derived chunk index), two different integrity contracts. Staleness model: `chunks.embed_model`
tag; `embed --stale` repairs; `doctor` reports `stale_embeds`/`stale_fts` informational (never
fails `ok`).

## 3. Config & secrets

Resolution chain everywhere: **CLI flag > env (`IRMINSUL_<KEY>`, dots→`_`) > `config.toml` >
DEFAULTS.** Keys are dot-namespaced *strings* — the key IS the API surface. `config <key> [value]`
is the only knob surface (positional form; **no `set`/`get` subcommands** despite old prose).
Secrets are **env-only by construction**: the config namespace simply never contains a secret
knob — the embedder reads `VOYAGE_API_KEY` from env at point of use. No name-sniffing.

## 4. Pipeline walkthrough

**Write — `put` / `import`.** Both funnel through `pages.upsert_page` (one sink): slug validation
(per-segment `[a-z0-9][a-z0-9._-]*`, `/`-separated) + namespace allowlist (fail closed) → frontmatter
split (`io.split_meta`: canonical `type/title/created/updated/tags/links` + v4 alias promotion,
remainder → JSON) → body re-chunk → FTS via triggers → tags (delete+reinsert) → links
(`replace_links`: body `[[wikilink]]` sweep + frontmatter `links:` merge via `via`, delete+reinsert
all page edges = re-put armor) → best-effort embed (paid; `embed_error` reported, never blocks).
`import` is idempotent slug-upsert, one transaction, `--dry-run`, defers embedding.

**Derive — embeddings.** `embed --stale` = repair/batch/resume via `stale_chunk_ids` (NULL/missing/
mismatched `embed_model`), batched ~64 texts/**call** (cross-page), stamps the tag. Bulk economics:
`import` (no per-file embed) then one `embed --stale` ≈ **12 calls for the full vault**, not 150.

**Read — `search "<q>" [--k N]`.** Tokenize → **FTS5 bm25 leg ∪ vec0 KNN leg** (query embedded) →
**RRF** fusion (`w_fs`/`w_vec` @ `rrf_k`) → optional **rerank-2.5** (reorders only; falls back to
RRF on failure + warns). Output carries `leg: hybrid|keyword|vector` — the **coverage/trust signal**
(which axes produced hits) — plus report-only `warnings:[{leg, error}]` for provider/leg FAILURES.
Soft-deleted pages excluded in BOTH legs. Keyword-only works without embeddings (degrade, don't
fail). `--k` capped 1..20 (config `search.limit` clamped too).

**Read — `graph <slug>`.** One-hop neighborhood, both directions, `via`-labeled; dangling targets
stored raw + `doctor` informational count. Missing slug → `exists:false` exit 0; malformed → exit 1.

**Lifecycle.** `delete`/`restore` = soft (recoverable window 72h); `prune` = hard purge past window
(sweeps chunks/embeddings/tags/links both directions); `backup` (VACUUM INTO) / `recover`
(whole-DB destructive swap — **deliberately no auto-migrate**: version fidelity, upgraded on next
open). `doctor` read-only unless `--fix`; stale schema → `ok:false` + `remedy` (paired repair verb:
`migrate` / `doctor --fix`).

**Fidelity — v4 frontmatter.** `split_meta`: promote alias date keys (`created_aliases`/
`updated_aliases` knobs) into typed `created`/`updated`, then **consume the key (D1 — never echo)**;
everything else unknown lands verbatim in the `pages.frontmatter` JSON column (sort_keys). Export
re-emits canonical block + remainder flattened in sorted order → **export→import→export is a byte
fixpoint**, so `dropped`/`dropped_keys` are dead (D2 — removed). Line: *promote on consumer, consume
the key, export canonical — byte-stable by construction.*

## 5. Security model (defend the boundaries)

Threat model = **accidents + LLM mistakes**, not a hostile local process (documented residual).
- Path safety: `paths.py` — explicit trust boundaries (`put --file`, `import <dir>`, `export --dir`)
  are caller-opened; confinement applies to **derived** paths only: resolve-then-`is_relative_to`
  root, reject `..`/junction-escapes/UNC `\\server\share`/device `\\.\`, wired into import recursion
  + every derived write.
- Size/cost caps (fail closed): `put.max_chars`, `import.max_file_bytes` (**stat-gated BEFORE read** —
  an oversized file is never loaded), `list.limit` clamp, `search.max_query_chars` reject-on-overflow
  (zero egress).
- Content-free logs: `safe_exc` strips httpx bodies → `Type status=N op=METHOD /path` only; key
  values never logged.
- CLI-only: zero sockets; exactly one outbound call in v1 (Voyage embed/rerank). No eval/exec on
  stored content.

## 6. Whiteboard test (protocol)

1. From a blank board, draw the full table schema (names + keys + comments) — §2.
2. Walk a `put` end-to-end naming every derived side effect (chunks, FTS triggers, tags, links, embed) — §4.
3. Walk a `search` showing both legs, RRF, rerank fallback, and what `leg`/`warnings` mean.
4. Explain the two-version firewall with a concrete story (we bumped DB to v4 without touching
   irminsul-io v1).
5. Defend 5 arbitrary decisions from §7. For each: claim + mechanism + what breaks without it.

## 7. Decision defense (claim → mechanism)

- **SQLite single-file over gbrain's PGLite dir** → one `cp`-safe file, WASM gone, FTS5+vec0 in one
  store; backups = `VACUUM INTO`.
- **vec0, not a custom ANN** → in-tree KNN, dim 1024 (Matryoshka voyage-4-large), delete+insert
  recompute (no UPDATE in vec0).
- **Slug-keyed identity, never id** → id is ephemeral (re-chunk/migration/cross-store); links key by
  slug. Upsert on slug = idempotent import.
- **Namespace allowlist** → top-level prefix must be in `namespace.allow`; kills agent-driven folder
  sprawl (the 156-file vault stays a tractable tree).
- **FTS-triggers vs app-owned vec0 split** → paid embed must never block/roll back a write; local FTS
  can be transactional. Staleness stored as the `embed_model` tag.
- **Page-granular links** → eliminates the chunk-id-reuse orphan class; armor = `src_page_id` sweep
  on re-put + `OR dst_slug` on hard-delete; soft-delete keeps edges (restore-safe).
- **Hybrid `updated` never-rewind `max`** → export→import→export fixpoint; history never rewinds.
- **v4 fidelity (JSON column, not table; generic preserve; alias-consume)** → per-key whitelists are
  a treadmill over unknown naming conventions; preserve everything, promote when a feature consumes.
  JSON column (not `page_meta`) because zero per-key consumers exist — future `json_extract` needs no
  schema change. Drop-lean alias keeps export byte-stable by construction.
- **Contract-regression fixture** → byte-pins the surface; shape drift fails CI instead of silently
  drifting the contract agents depend on.
- **CLI-only / env-only secrets / content-free logs / caps** → §5, defensible as "the process has no
  surface an agent can abuse beyond what it was asked to do."

## 8. Cutover story (gated on THIS doc being cleared — own event, not parallel run)

1. `gbrain export` the live DB to the vault/a backup FIRST (recoverable source regardless of drift).
2. `irminsul import --dry-run ~/projects/brain` → real error/frontmatter inventory.
3. `irminsul import ~/projects/brain` → `irminsul embed --stale` (~12 batched calls).
4. Verify: `doctor` green, `search`/`graph` spot-checks.
5. Stand gbrain down. The md tree stays as the human/import view (the vault is irminsul's output).
