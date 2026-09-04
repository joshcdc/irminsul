"""One-off cutover driver: paced embed --stale for the real store.
Voyage key is free-tier (no payment method): 3 RPM / 10K TPM.
A 64-text batch (~13K tokens) trips TPM, so we batch 16 texts (~3.3K tokens)
at ~20s spacing (3 RPM). Full vault ~130K tokens => ~13 min, floor-set by TPM.
Resumable: stale_chunk_ids skips already-tagged rows (safe to interrupt).
"""
import sys, time
sys.path.insert(0, "src")

from irminsul import db, vectors, config as cfg_mod

model = cfg_mod.resolve("embed.model")
db_path = cfg_mod.expand(cfg_mod.resolve("db.path"))

conn = db.connect(db_path)
db.load_vec(conn)
db.migrate(conn)

from irminsul.cli import _make_embedder
emb = _make_embedder()

BATCH = 12
SPACING = 25.0   # 3 RPM and 10K TPM budget with margin
MAX_BACKOFF = 60.0

def embed_batch(texts):
    attempt = 0
    while True:
        try:
            return emb.embed(texts, input_type="document")
        except Exception as e:
            status = getattr(getattr(e, "response", None), "status_code", None)
            if status != 429:
                raise
            attempt += 1
            sleep = min(SPACING * attempt, MAX_BACKOFF)
            print(f"  429 → backoff {sleep:.0f}s (attempt {attempt})", flush=True)
            time.sleep(sleep)

total_done = 0
run = 0
while True:
    ids = vectors.stale_chunk_ids(conn, model)
    if not ids:
        break
    run += 1
    texts = [r[0] for r in conn.execute(
        f"SELECT chunk_text FROM chunks WHERE id IN ({','.join('?' * len(ids))}) ORDER BY id", ids)]
    done_this_run = 0
    for i in range(0, len(texts), BATCH):
        t0 = time.time()
        vecs = embed_batch(texts[i:i + BATCH])
        vectors.add_embeddings(conn, ids[i:i + BATCH], vecs, model)
        conn.commit()
        done_this_run += len(texts[i:i + BATCH])
        elapsed = time.time() - t0
        remain = max(0.0, SPACING - elapsed)
        print(f"run {run}: +{len(texts[i:i+BATCH])} embedded ({done_this_run}/{len(texts)}), sleep {remain:.0f}s", flush=True)
        time.sleep(remain)
    total_done += done_this_run
    print(f"run {run} complete: +{done_this_run} this pass, {total_done} total so far", flush=True)

print(f"ALL DONE — {total_done} embeddings written, no stale chunks remain", flush=True)
