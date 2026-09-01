"""B9 — contract-regression fixture.

A deterministically-seeded store + a curated command set; every `--json` stdout is
captured byte-exact and pinned in `examples/transcript.json`. Any output drift on
the pinned surface fails CI. Intentional re-pins: `IRMINSUL_UPDATE_FIXTURE=1`.

Pin rule (spec §7): build v4 -> pin ONCE -> knowledge bar. One pin, no re-pin churn.
`get`'s pre-existing `id` emission is pinned as-is (additive drift accepted earlier).

Determinism guarantees:
- every seed page carries explicit canonical `created`/`updated` (no clock)
- frontmatter alias keys exercise D1 consume; foreign keys exercise the remainder
- `IRMINSUL_EMBED_PROVIDER=fake` (deterministic sha256 vectors) + `IRMINSUL_SEARCH_RERANK=false`
- `export` stdout is NOT pinned (contains a path); the exported FILE BYTES are pinned instead
"""

import json
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SEED = ROOT / "examples" / "seed-tree"
TRANSCRIPT = ROOT / "examples" / "transcript.json"

UPDATE = os.environ.get("IRMINSUL_UPDATE_FIXTURE") == "1"

PUT_DELTA = (
    "---\ntype: concept\ntitle: Delta\n"
    "created: 2026-08-07T00:00:00.000Z\nupdated: 2026-08-07T00:00:00.000Z\n"
    "captured_at: 2026-08-24T00:00:00.000Z\ncustom_note: hello\n"
    "---\nDelta page with a custom foreign key.")


def _cli(args, home, input=None, extra_env=None):
    env = dict(os.environ)
    env["HOME"] = str(home)
    env["USERPROFILE"] = str(home)
    env.setdefault("IRMINSUL_EMBED_PROVIDER", "fake")
    env.setdefault("IRMINSUL_SEARCH_RERANK", "false")
    if extra_env:
        env.update(extra_env)
    return subprocess.run(
        [sys.executable, "-m", "irminsul", *args],
        capture_output=True, text=True, env=env, input=input, cwd=str(ROOT),
    )


def _collect(tmp_path):
    home = tmp_path / "h"
    r = _cli(["init", "--dir", str(tmp_path / "vault"), "--json"], home)
    assert r.returncode == 0, r.stderr
    steps = []

    def step(name, args, input=None):
        res = _cli(args, home, input=input)
        assert res.returncode == 0, f"{name}: {res.stderr}"
        steps.append({"name": name, "cmd": args, "stdout": res.stdout})

    step("stats", ["stats", "--json"])
    step("import", ["import", str(SEED), "--json"])
    step("import-idempotent", ["import", str(SEED), "--json"])
    step("put-foreign", ["put", "concepts/delta", "--json"], input=PUT_DELTA)
    step("get-alpha", ["get", "concepts/alpha", "--json"])
    step("get-delta", ["get", "concepts/delta", "--json"])
    step("list", ["list", "--json"])
    step("graph-alpha", ["graph", "concepts/alpha", "--json"])
    step("doctor", ["doctor", "--json"])
    step("migrate", ["migrate", "--json"])
    step("search", ["search", "alpha", "--json"])
    step("prune", ["prune", "--older-than", "0", "--json"])

    # export: pin the exported FILE BYTES (byte-stable), not its path-embedding stdout
    exp = tmp_path / "exp"
    r = _cli(["export", "--dir", str(exp), "--json"], home)
    assert r.returncode == 0, r.stderr
    exported = {str(p.relative_to(exp)): p.read_text(encoding="utf-8")
                for p in sorted(exp.rglob("*.md"))}
    return {"steps": steps, "exported": exported}


def test_contract_transcript_byte_stable(tmp_path):
    record = _collect(tmp_path)
    if UPDATE:
        TRANSCRIPT.parent.mkdir(parents=True, exist_ok=True)
        TRANSCRIPT.write_text(json.dumps(record, indent=2) + "\n", encoding="utf-8")
        return
    pinned = json.loads(TRANSCRIPT.read_text(encoding="utf-8"))
    assert record == pinned, (
        "CONTRACT OUTPUT DRIFTED. Diff pinned examples/transcript.json vs a fresh run "
        "(scaffold: IRMINSUL_UPDATE_FIXTURE=1 only for INTENTIONAL re-pins after review).")
