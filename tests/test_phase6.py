"""Phase 6 — v4 schema: additive pages.frontmatter JSON column (fidelity) + write path.

The v4 delta is a single ALTER TABLE ADD COLUMN — the whole point is that it
is additive and lossless: no vec0 touch, no data rewrite, NO re-embed event.
These tests pin that property so a future migration can't silently burn
embeddings again (the v2 lesson). Plus the Phase-6 write-path decisions:
D1 alias-consume (never echo) and D2 dropped-keys removal.
"""

import json
import os
import subprocess
import sys
from pathlib import Path

from irminsul import db

ROOT = Path(__file__).resolve().parent.parent

# Faithful v3 store (Phase 3 state): pages WITHOUT frontmatter, vec0 float[1024],
# page-granular links. Used to prove the v3 -> v4 delta specifically.
SCHEMA_V3 = """
PRAGMA user_version = 3;
create table pages (
  id integer primary key,
  slug text unique not null,
  type text not null default 'note',
  title text,
  created text not null default (datetime('now')),
  updated text not null default (datetime('now')),
  deleted_at text,
  content_md text not null
);
create table chunks (
  id integer primary key,
  page_id integer not null references pages(id),
  seq integer not null,
  chunk_text text not null,
  embed_model text
);
create index idx_chunks_page on chunks(page_id);
create virtual table chunks_fts using fts5(chunk_text, content='chunks', content_rowid='id');
create virtual table chunk_embeddings using vec0(
  chunk_id integer primary key,
  embedding float[1024]
);
create table links (
  src_page_id integer not null,
  dst_slug text not null,
  kind text not null default 'wikilink',
  via text not null default 'body',
  primary key (src_page_id, dst_slug, kind)
);
create table tags (page_id integer references pages(id), tag text);
create table meta (k text primary key, v text);
insert into meta(k, v) values ('schema_version', '3'), ('embed_model', 'voyage-4-large');
create trigger chunks_ai after insert on chunks begin
  insert into chunks_fts(rowid, chunk_text) values (new.id, new.chunk_text);
end;
create trigger chunks_ad after delete on chunks begin
  insert into chunks_fts(chunks_fts, rowid, chunk_text) values('delete', old.id, old.chunk_text);
end;
create trigger chunks_au after update on chunks begin
  insert into chunks_fts(chunks_fts, rowid, chunk_text) values('delete', old.id, old.chunk_text);
  insert into chunks_fts(rowid, chunk_text) values (new.id, new.chunk_text);
end;
"""


def test_fresh_init_is_v4_with_frontmatter_column(tmp_path):
    conn = db.connect(tmp_path / "irminsul.db")
    assert db.load_vec(conn)
    assert db.migrate(conn) == 4
    assert conn.execute("PRAGMA user_version").fetchone()[0] == 4
    cols = [r[1] for r in conn.execute("PRAGMA table_info(pages)")]
    assert "frontmatter" in cols
    conn.close()


def test_migrate_v3_to_v4_is_additive_lossless_no_reeembed(tmp_path):
    p = tmp_path / "irminsul.db"
    conn = db.connect(p)
    assert db.load_vec(conn)
    conn.executescript(SCHEMA_V3)
    # Populated v3 store: page + chunk (embedded, tagged) + link edge.
    conn.execute(
        "INSERT INTO pages(slug, type, title, content_md) "
        "VALUES ('concepts/v4seed', 'concept', 'Seed', 'body text')")
    ch = conn.execute(
        "INSERT INTO chunks(page_id, seq, chunk_text, embed_model) "
        "VALUES (1, 0, 'body text', 'voyage-4-large')")
    conn.execute("INSERT INTO tags(page_id, tag) VALUES (1, 'seed')")
    conn.execute(
        "INSERT INTO links(src_page_id, dst_slug, kind, via) "
        "VALUES (1, 'concepts/other', 'wikilink', 'body')")
    conn.commit()

    vec0_before = conn.execute(
        "SELECT sql FROM sqlite_master WHERE name = 'chunk_embeddings'").fetchone()[0]
    meta_before = {r["k"]: r["v"] for r in conn.execute("SELECT k, v FROM meta")}

    assert db.migrate(conn) == 4
    assert conn.execute("PRAGMA user_version").fetchone()[0] == 4

    # Additive: column exists, pre-existing rows untouched (frontmatter NULL until
    # the Phase-6 write path populates it).
    row = conn.execute(
        "SELECT slug, content_md, frontmatter FROM pages WHERE id = 1").fetchone()
    assert row["slug"] == "concepts/v4seed"
    assert row["content_md"] == "body text"
    assert row["frontmatter"] is None
    assert conn.execute("SELECT count(*) FROM pages").fetchone()[0] == 1
    assert conn.execute("SELECT count(*) FROM chunks").fetchone()[0] == 1
    assert conn.execute("SELECT count(*) FROM tags").fetchone()[0] == 1
    assert conn.execute("SELECT count(*) FROM links").fetchone()[0] == 1
    # FTS still live (triggers intact, not recreated).
    assert db.fts_ok(conn)

    # NO re-embed burn: vec0 table definition byte-identical (never DROPPED),
    # chunk embed tags survive, meta embed_model unchanged.
    assert conn.execute(
        "SELECT sql FROM sqlite_master WHERE name = 'chunk_embeddings'").fetchone()[0] == vec0_before
    assert conn.execute("SELECT embed_model FROM chunks WHERE id = ?", (ch.lastrowid,)).fetchone()[0] == "voyage-4-large"
    meta_after = {r["k"]: r["v"] for r in conn.execute("SELECT k, v FROM meta")}
    assert meta_after["embed_model"] == meta_before["embed_model"] == "voyage-4-large"
    assert meta_after["schema_version"] == "4"

    # Structural proof of intent: the v4 delta is a pure ADD COLUMN, never a DROP.
    assert "frontmatter" in db.MIGRATIONS[4]
    assert "DROP" not in db.MIGRATIONS[4]
    assert "chunk_embeddings" not in db.MIGRATIONS[4]
    conn.close()


def test_migrate_idempotent_on_v4(tmp_path):
    conn = db.connect(tmp_path / "irminsul.db")
    assert db.load_vec(conn)
    db.migrate(conn)
    assert db.migrate(conn) == 4  # re-run on current store = no-op, no error
    conn.close()


# ------------------------------------------------------------------ CLI write path (Phase 6)

def _cli(args, home, input=None, extra_env=None):
    env = dict(os.environ)
    env["HOME"] = str(home)
    env["USERPROFILE"] = str(home)
    env.setdefault("IRMINSUL_EMBED_PROVIDER", "fake")  # CLI tests run offline
    if extra_env:
        env.update(extra_env)
    return subprocess.run(
        [sys.executable, "-m", "irminsul", *args],
        capture_output=True, text=True, env=env, input=input, cwd=str(ROOT),
    )


def _init_home(tmp_path):
    home = tmp_path / "h"
    r = _cli(["init", "--dir", str(tmp_path / "vault"), "--json"], home)
    assert r.returncode == 0, r.stderr
    return home


def test_put_promotes_alias_and_stores_remainder(tmp_path):
    home = _init_home(tmp_path)
    content = (
        "---\ntype: concept\ncreated_at: 2026-08-20T10:00:00.000Z\n"
        "captured_at: 2026-08-24T00:00:00.000Z\nstatus: active\ntitle: Alias Probe\n"
        "---\nbody words")
    r = _cli(["put", "concepts/alias-probe", "--json"], home, input=content)
    assert r.returncode == 0, r.stderr
    out = json.loads(r.stdout)
    assert "dropped_keys" not in out                       # D2: gone
    assert out["created"] == "2026-08-20T10:00:00.000Z"    # promoted from alias
    fm = out["frontmatter"]
    assert "created_at" not in fm                           # D1: alias consumed, never echoed
    assert fm["captured_at"] == "2026-08-24T00:00:00.000Z"  # verbatim
    assert fm["status"] == "active"
    # get round-trips the stored remainder
    g = json.loads(_cli(["get", "concepts/alias-probe", "--json"], home).stdout)
    assert g["frontmatter"] == fm and "created_at" not in g["frontmatter"]


def test_import_reports_frontmatter_per_file_and_removes_dropped(tmp_path):
    home = _init_home(tmp_path)
    tree = tmp_path / "tree"
    (tree / "concepts").mkdir(parents=True)
    (tree / "concepts" / "a.md").write_text(
        "---\ntype: concept\ncreated_at: 2026-01-01\ncaptured_via: handoff-plan\n---\nA body",
        encoding="utf-8")
    (tree / "concepts" / "b.md").write_text("---\ntype: concept\n---\nB body", encoding="utf-8")
    r = _cli(["import", str(tree), "--json"], home)
    assert r.returncode == 0, r.stderr
    out = json.loads(r.stdout)
    assert "dropped" not in out                             # D2: gone
    fm = out["frontmatter"]
    assert len(fm) == 1 and fm[0]["file"] == "concepts/a.md"
    assert "created_at" not in fm[0]["keys"]                # D1: alias consumed
    assert "captured_via" in fm[0]["keys"]                  # foreign key preserved


def test_alias_knobs_empty_means_no_promotion(tmp_path):
    home = _init_home(tmp_path)
    content = "---\ncreated_at: 2026-08-20\n---\nbody"
    r = _cli(["put", "concepts/nopromo", "--json"], home, input=content,
             extra_env={"IRMINSUL_FRONTMATTER_CREATED_ALIASES": ""})
    assert r.returncode == 0, r.stderr
    out = json.loads(r.stdout)
    assert out["created"] != "2026-08-20"                   # no promotion
    assert out["frontmatter"]["created_at"] == "2026-08-20"  # preserved verbatim anyway


# ------------------------------------------------------------- export determinism (gates 6-7)

def test_export_reemits_remainder_and_import_is_fixpoint(tmp_path):
    home = _init_home(tmp_path)
    content = ("---\ntype: concept\ncaptured_at: 2026-08-24T00:00:00.000Z\n"
               "status: active\ncaptured_via: handoff-plan\ntags:\n  - x\n---\nbody words")
    r = _cli(["put", "concepts/fixpt", "--json"], home, input=content)
    assert r.returncode == 0, r.stderr
    out1 = tmp_path / "out1"
    assert _cli(["export", "--dir", str(out1), "--json"], home).returncode == 0
    f1 = (out1 / "concepts" / "fixpt.md").read_text(encoding="utf-8")
    assert "captured_at: 2026-08-24T00:00:00.000Z" in f1
    assert "status: active" in f1
    assert "captured_via: handoff-plan" in f1
    # re-import from the exported file -> second export is byte-identical (fixpoint)
    assert _cli(["import", str(out1), "--json"], home).returncode == 0
    out2 = tmp_path / "out2"
    assert _cli(["export", "--dir", str(out2), "--json"], home).returncode == 0
    f2 = (out2 / "concepts" / "fixpt.md").read_text(encoding="utf-8")
    assert f1 == f2  # export -> import -> export is a byte fixpoint, foreign keys included


def test_export_bytes_independent_of_source_key_order(tmp_path):
    home = _init_home(tmp_path)
    shuffled = ("---\ntype: concept\ncreated: 2026-08-01T00:00:00.000Z\n"
                "updated: 2026-08-02T00:00:00.000Z\nstatus: active\n"
                "captured_at: 2026-08-24T00:00:00.000Z\ncaptured_via: handoff-plan\n---\nbody")
    canonical = ("---\ntype: concept\ncaptured_at: 2026-08-24T00:00:00.000Z\n"
                 "captured_via: handoff-plan\nstatus: active\n"
                 "created: 2026-08-01T00:00:00.000Z\nupdated: 2026-08-02T00:00:00.000Z\n---\nbody")
    for i, text in enumerate((shuffled, canonical)):
        r = _cli(["put", f"concepts/det{i}", "--json"], home, input=text)
        assert r.returncode == 0, r.stderr
    d = tmp_path / "det"
    assert _cli(["export", "--dir", str(d), "--json"], home).returncode == 0

    def fm_block(path):
        lines = path.read_text(encoding="utf-8").splitlines()
        return "\n".join(lines[1:lines.index("---")])

    b1 = fm_block(d / "concepts" / "det0.md")
    b2 = fm_block(d / "concepts" / "det1.md")
    assert b1 == b2  # same remainder, different source order -> identical canonical+remainder bytes
