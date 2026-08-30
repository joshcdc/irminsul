# Phase 5 — Security Hardening + Agent UX Spec (changelog-ready)

Status: **SHIPPED (2026-08-29)** — decisions 1–5 + launcher built; full suite **81 passed** (incl. 29 phase-5 adversarial tests); verify gates 1–11 green incl. the `--json` loop over every command (gate 7, real run). Superseded-on-ship by the plan changelog entry; kept as the design record.
Approved scope: security-hardening audit (§3.6 as the checklist) + agent-facing packaging (AGENT_GUIDE.md already live; integrations/, launcher, README-security in this phase).
No schema change — no migration, no backup needed.

## 1. Locked decisions

1. **Trust boundaries (the `put --file / import <dir> / export --dir` rule).** Explicitly-handed paths are trust boundaries — the caller (user or agent) opens the gate by choice; NOT confined. Confinement applies only to **derived paths**: slug→filename in `export`, `import` recursion walking, and anything irminsul touches inside `~/.irminsul`. Without this pinned, path-safety code gets written twice.
2. **Threat-model bar.** The audit hardens against **accidents and LLM mistakes** (tired agent `import C:\Windows`, hallucinated `../`, poisoned content) — **not** a hostile local process with user privileges (undefendable; building that would be theater). Host compromise is a documented residual (§3.6 boundary 2).
3. **Windows test scaffolding.** Symlink creation needs admin/Developer Mode; **junctions (`cmd /c mklink /j`) do not**. Adversarial fixtures use junctions + the standard `skip if not privileged` pattern.
4. **Size/k cap knobs** (one DEFAULTS edit in `config.py`). Names locked:
   - `put.max_chars` — per-`put` content cap (new)
   - `import.max_file_bytes` — per-file cap on `import` recursion (new)
   - `list.limit` — result cap for `irminsul list` (new; surface default 1000)
   - `search.limit` — **already exists** (default 5); keep
   - `search.max_query_chars` — query-length cap, per §3.6-9 cost control (new; **locked: reject-on-overflow**, default 500). `len(query) > cap` → exit 1, metadata-only error, **zero token spend**. Never truncate-and-proceed.
   - `backup.keep` (existing 10) / `chunk.size`+`chunk.overlap` (existing 600/60) — already shipped, no change.
   - Resolution: CLI flag > env (`IRMINSUL_<KEY>`, derived by `env_name()`) > config file > default — unchanged chain.
5. **Secrets — env-only, by construction. No name-sniffing.** The config namespace simply never contains a secret: the embedder reads `os.environ["VOYAGE_API_KEY"]` directly at point of use (already true today), never through `resolve()`. Consequences:
   - (a) refuse to store key-shaped values → structural: unknown knob, no key exists in DEFAULTS;
   - (b) `config get` can't print what doesn't exist;
   - (c) `doctor` warns on missing key presence (name only, never value).
   - Optional, spec'd-not-built: explicit `SECRET_KEYS` set the day `rag`'s `llm.api_key`/`llm.api_token` lands — decision made at point of definition in source, not by substring match at runtime.

## 2. §3.6 checklist → build mapping (what "audited in Phase 5" means)

| §3.6 # | Claim | Build in Phase 5 | Already shipped? |
|---|---|---|---|
| 5 | Path traversal / symlink/junction/UNC/dev-path — realpath-under-root | `realpath()`-then-`is_relative_to(root)` on every derived-path op incl. `import` recursion; reject `../`, absolute-outside-root, junctions/symlinks pointing out, `\\server\share`, `\\.\` | No — **unbuilt** |
| 6 | Slug segment whitelist + namespace allowlist | — (already enforced fail-closed on `put`/`import`) | **Yes** |
| 7 | Key leakage | Env-only (decision 5) + content-free logs (below) | Partial (env-only true today; doctor presence check new) |
| 9 | DoS via hostile input | `put.max_chars`, `import.max_file_bytes`, `list.limit`, `search.max_query_chars` (decision 4) | Partial (`--k`≤20 clamp + `backup.keep` shipped Phase 2/1) |
| 10 | Log poisoning / sensitive-data spills | **Content-free logs**: errors/logs carry slugs + metadata only; never chunk text, queries, results, or key values. Enforced at the single logging helper. | No — **unbuilt** |
| 11 | Retrieved content executing code | Audit only — confirm no eval/exec path on stored content in v1 | Verify |
| 1–4, 8 | Remote surface / authZ / shell / SQL injection / single egress | Audit pass only — confirm no regression (argparse argv, parameterized db.py, no socket, exactly-one-egress invariant) | Verify |

**Import hardening** (plan Phase 5): frontmatter normalization to flat known keys (already report-only), per-file size caps via `import.max_file_bytes`, no out-of-root/non-namespaced `[[links]]` (writer drops invalid targets report-only today).

## 3. Adversarial fixture plan (decision 3)

- Junction-based escapes (`mklink /j`) for symlink-class rejection on Windows; `skip if not privileged` for POSIX symlink variants.
- Fixtures: `../`-traversal slugs and paths, absolute-path `import`, path-inside-junction pointing outside root, UNC `\\server\share`, device `\\.\` — each must **fail closed** (exit 1, no read/write).
- `--json` loop over every command parses clean (no payload leakage in error output).

## 4. Agent UX packaging (non-security, same phase)

- `AGENT_GUIDE.md` — **already live** in repo root (syntax block); refresh only if contract text drifts.
- `integrations/` — new dir: `openai-function.json`, `claude-tool.json`, `system-prompt.md`, all describing the frozen irminsul-io v1 contract (built from `CONTRACT.md`; pinned by Phase 6 contract-regression).
- `README.md` — security section: threat model, trust boundaries, env-only secrets, content-free logs, residuals (§3.6 boundaries).
- `scripts/irminsul.ps1` launcher — see §5.

## 5. Launcher spec (`scripts/irminsul.ps1`)

- **Path:** `scripts/irminsul.ps1`; venv + `doctor` gate before any command runs.
- **Gate → hard-fail:** venv missing OR `doctor --json` not `ok:true` → refuse to launch, print the failing check(s), exit non-zero. No warn-and-continue.
- **Pass-through:** after the gate, forward all args verbatim to `irminsul` (e.g. `./irminsul.ps1 search "..."`). No `--json` wrapping.
- **Quoting:** ALL paths quoted — home is `C:\Users\Joshua Chung` (space).
- Health checks implied by the gate: venv exists, `doctor` exits 0 with `ok:true`, schema current (doctor), embed health as doctor reports it.

## 6. Verify gates (each must pass green)

1. `../`-traversal on `get`/`put` (via slug or `--file`) → fails closed, exit 1, no file touched.
2. Absolute-path `import <dir>` / `export --dir` → **allowed** (trust boundary, decision 1); but the import **recursion** must not escape the named root — a junction/symlink inside the tree pointing outside is reported in `errors` and never read.
3. Junction-inside-vault pointing outside root → `export`/`import` refuse the escaped path.
4. UNC `\\server\share` and `\\.\` device path → refused.
5. Key-shaped value in config → cannot be stored; `config get` has no key to find; `doctor` flags presence-by-name only.
6. Error path triggered with secret/query/chunk content present → stderr contains metadata only, never payload (content-free logs enforced).
7. `--json` loop over every command → clean parse, no secret/payload strings.
8. `scripts/irminsul.ps1` on a broken venv → refuses, prints failing check, exit non-zero; on healthy store → passes gate, forwards args.
9. `integrations/*.json` byte-match `CONTRACT.md` descriptions (pre-pin, Phase 6 will assert byte-stable).
10. Single-egress invariant re-verified: no new outbound call added by Phase 5.
11. Query over `search.max_query_chars` → rejected exit 1, no embed/rerank call made (assert 0 egress).

## 7. Migration note (for the plan changelog)

Phase 5 touches **no schema** — one `DEFAULTS` edit in `config.py`, new `scripts/` handling, README/integrations additions. Real store stays at current version; no migration, no backup, no re-embed. `doctor` gains only presence-check behavior (no schema read).
