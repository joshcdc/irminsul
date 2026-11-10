# irminsul-io v1 — frozen promise about CLI bytes

Version: **v1** (frozen at Phase 0). Output-shape changes ship as **v2**; agents
parse against the contract version, never the evolving CLI. Independent of the
DB `user_version` — a schema migration doesn't bump the contract.

## Hard rules
- With `--json`, **stdout is ONLY JSON** — no logs, banners, or trailing noise.
- **Errors go to stderr only.**
- **Exit codes:** `0` ok · `1` user error · `2` infra error.
- **Stable field names & types per command** (shapes below).
- Result JSON is never truncated mid-stream; retrieval is capped (`--limit`).
- `doctor --json` **`ok` = structural integrity only** (config, schema, vec0/fts5
  present, no dup slugs). `stale_embeds` / `stale_fts` are informational readiness
  counts — nonzero does NOT fail `ok`; agents must read them before trusting
  search/vector retrieval.
- `doctor` is **read-only unless `--fix`** (default: inspect, never mutate — safe to
  point at backups or pre-migration copies). `--fix` runs the same idempotent
  migration `irminsul migrate` performs, then re-checks. A stale schema fails `ok`
  with a `remedy` hint rather than a dead end.
- Schema upgrades are **idempotent and automatic**: every non-rootless command
  except `backup`/`recover` migrates on open; `backup`/`recover` deliberately preserve
  version fidelity (a snapshot restores as-saved, upgraded on next open).

## Commands (status: implemented | planned)
Machine-readable specs: `irminsul help --json` · `irminsul schema <cmd> --json` (ROOTLESS).

| command | status | output shape (--json) |
|---|---|---|
| `init --dir` | implemented | `{ok, repo_path, db_path, schema_version, config, dirs_created, git}` |
| `doctor [--fix]` | implemented | `{ok, checks:{config, repo_path_exists, db_path_exists, vec0_loaded, schema_version, schema_ok, fts5, vec0_table, dup_slugs, stale_embeds, stale_fts, dangling_links}, migrated? (--fix only), remedy? (when schema stale)}` — `dangling_links` = edges whose dst has no page (informational, stored-raw policy) |
| `migrate` | implemented | `{ok, from, to, upgraded, schema_version}` — idempotent; also auto-runs on any command that opens the store |
| `help` | implemented (rootless) | `{contract, version, rootless, exit_codes, commands}` |
| `schema <cmd>` | implemented (rootless) | one command's spec |
| `config [key [value]]` | implemented (rootless) | `{key, value, source}` or full dump |
| `put <slug> [--file] [--no-embed]` | implemented | `{ok, slug, page_id, changed, chunks, embedded, type, title, created, updated, no_embed?, embed_error?, frontmatter?, invalid_links?}` — embeds fresh chunks on write by default (best-effort: `embed_error` reported, never blocks; `--no-embed` leaves them stale for `embed --stale`); `invalid_links?` report-only: link targets (body ``[[x]]`` or frontmatter `links:`) that failed slug validation, never stored; `frontmatter?` (v4) additive: the non-consumed frontmatter remainder stored verbatim (absent when none) |
| `get <slug>` | implemented | `{slug, type, title, created, updated, deleted_at, content, frontmatter?}` — `frontmatter?` (v4) additive: the stored non-consumed remainder, object (absent when none) |
| `list [--limit N] [--include-deleted]` | implemented | `{items:[{slug, type, title, updated, deleted_at}], count}` |
| `stats` | implemented | `{ok, pages, active, deleted, chunks, tags}` |
| `delete / restore <slug>` | implemented | `{ok, slug, deleted_at}` |
| `prune --older-than HOURS` | implemented | `{ok, pruned, older_than_hours}` |
| `backup [--keep N]` | implemented | `{ok, snapshot, size, kept, removed:[str]}` |
| `recover <ts\|path> --yes` | implemented | `{ok, from, to}` |
| `import <dir> [--dry-run]` | implemented (idempotent) | `{ok, dry_run, imported, unchanged, skipped, errors:[{file, error}], frontmatter?, invalid_links?}` — `imported` = files whose page state actually changed; `unchanged` = byte-identical files skipped WITHOUT re-chunking (re-chunking would delete the page's vec0 embeddings and force a paid re-embed); `frontmatter?` (v4) additive: per-file non-consumed remainder preserved verbatim, `[{file, keys}]` (absent when none); `invalid_links?` report-only: link targets rejected per file |
| `export --dir PATH` | implemented | `{ok, exported, dir}` |
| `embed [--stale]` | implemented | `{ok, embedded, stale, provider, model}` — `--stale` = repair/batch/resume (embed only NULL/mismatched tags); bare = embed all; soft-deleted pages never embedded |
| `search "<query>" [--k N]` | implemented | `{ok, query, count, leg, results:[{chunk_id, slug, title, type, score, excerpt}], warnings?}` — FTS5 ∪ vec0 KNN → RRF → rerank-2.5; `leg` = hybrid\|keyword\|vector (coverage signal); `warnings` report-only provider/leg failures; `--k` capped 1..20 (config `search.limit` clamped too); soft-deleted excluded; keyword search works without embeddings |
| `graph <slug>` | implemented | `{slug, exists, outgoing:[{dst_slug, kind, via:[body\|frontmatter]}], incoming:[{src_slug}]}` — one-hop neighborhood, both directions, all sources merged; `via` = which channel(s) produced the edge (``[[wikilink]]`` in body and/or `links:` in frontmatter); dangling edges stored raw and listed; **missing slug → `exists:false`, empty lists, exit 0** (malformed slug → exit 1) |
| `rag` | planned (post-v1 Phase 4) | `{answer, citations:[{slug, score}]}` |

## Rootless commands
`help`, `schema`, `config` — run with no Irminsul configured, so a fresh agent can
discover the contract before any store exists.
