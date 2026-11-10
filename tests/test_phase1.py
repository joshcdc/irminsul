import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from irminsul import chunk as chunking
from irminsul import db
from irminsul import io as kbio
from irminsul import pages

ROOT = Path(__file__).resolve().parent.parent


def _cli(args, home, input=None):
    env = dict(os.environ)
    env["HOME"] = str(home)
    env["USERPROFILE"] = str(home)
    env.setdefault("IRMINSUL_EMBED_PROVIDER", "fake")  # CLI tests run offline
    return subprocess.run(
        [sys.executable, "-m", "irminsul", *args],
        capture_output=True, text=True, env=env, input=input, cwd=str(ROOT),
    )


def _setup(tmp_path):
    home = tmp_path / "h"
    root = tmp_path / "vault"
    r = _cli(["init", "--dir", str(root), "--json"], home)
    assert r.returncode == 0, r.stderr
    return home, root


# ------------------------------------------------------------------ unit: chunking

def test_chunk_basic():
    text = " ".join("word" for _ in range(400))
    parts = chunking.chunk_text(text, size=120, overlap=30)
    assert parts and all(parts)
    for p in parts:
        assert len(p) <= 160  # size + backoff bound
    assert len(parts) > 1


def test_chunk_small_and_empty():
    assert chunking.chunk_text("hi", 600, 60) == ["hi"]
    assert chunking.chunk_text("", 600, 60) == []


# ------------------------------------------------------------------ unit: frontmatter

def test_frontmatter_parse():
    text = ("---\ntype: project\ntitle: Foo Bar\ncreated: 2026-01-01 00:00:00\ntags:\n"
            "  - a\n  - b\n---\n\nbody text\n\nmore")
    meta, body = kbio.parse_frontmatter(text)
    assert meta["type"] == "project"
    assert meta["title"] == "Foo Bar"
    assert meta["created"] == "2026-01-01 00:00:00"
    assert meta["tags"] == ["a", "b"]
    assert body == "body text\n\nmore"


def test_frontmatter_absent():
    assert kbio.parse_frontmatter("plain body") == ({}, "plain body")


def test_frontmatter_build_roundtrip():
    fm = kbio.build_frontmatter(type="note", title="X", created="c", updated="u", tags=["t"])
    meta, body = kbio.parse_frontmatter(fm + "BODY")
    assert meta["type"] == "note" and meta["title"] == "X"
    assert meta["tags"] == ["t"]
    assert body == "BODY"


# ------------------------------------------------------------------ unit: slugs

def test_slug_validation():
    pages.validate_slug("concepts/foo_bar-1")
    pages.validate_slug("a")
    for bad in ("../x", "concepts/..", "concepts//x", "Concepts/x", "concepts/foo bar", ""):
        with pytest.raises(pages.SlugError):
            pages.validate_slug(bad)


def test_namespace_allowlist():
    allowed = ["concepts", "projects"]
    assert pages.check_namespace("concepts/x", allowed) == "concepts/x"
    with pytest.raises(pages.SlugError):
        pages.check_namespace("admin/x", allowed)


def test_tags_normalized_and_deduped(tmp_path):
    home, root = _setup(tmp_path)
    fm = "---\ntype: note\ntags:\n  - Alpha\n  - alpha\n  - '  Beta  '\n---\n\nbody"
    r = _cli(["put", "concepts/tags", "--json"], home, input=fm)
    assert r.returncode == 0, r.stderr
    s = json.loads(_cli(["stats", "--json"], home).stdout)
    assert s["tags"] == 2  # deduped Alpha/alpha -> one row; 'Beta' stripped


# ------------------------------------------------------------------ integration: put/list/stats

def test_put_upsert_stats_and_fail_closed(tmp_path):
    home, root = _setup(tmp_path)

    r = _cli(["put", "concepts/alpha", "--json"], home, input="# Alpha\n\nhello world")
    assert r.returncode == 0, r.stderr
    d = json.loads(r.stdout)
    assert d["ok"] and d["changed"] == "created" and d["chunks"] == 1

    r2 = _cli(["put", "concepts/alpha", "--json"], home, input="# Alpha v2")
    assert json.loads(r2.stdout)["changed"] == "updated"

    s = json.loads(_cli(["stats", "--json"], home).stdout)
    assert s["pages"] == 1 and s["active"] == 1 and s["chunks"] == 1  # delta 0 on re-put

    g = json.loads(_cli(["get", "concepts/alpha", "--json"], home).stdout)
    assert g["content"] == "# Alpha v2"

    # fail closed: traversal slug + disallowed namespace
    r3 = _cli(["put", "../../x", "--json"], home, input="x")
    assert r3.returncode == 1
    r4 = _cli(["put", "admin/x", "--json"], home, input="x")
    assert r4.returncode == 1 and "allowlist" in r4.stderr

    lst = json.loads(_cli(["list", "--json"], home).stdout)
    assert lst["count"] == 1 and lst["items"][0]["slug"] == "concepts/alpha"


# ------------------------------------------------------------------ integration: delete/restore/prune

def test_delete_restore_prune(tmp_path):
    home, root = _setup(tmp_path)
    _cli(["put", "concepts/gone", "--json"], home, input="bye")

    delr = json.loads(_cli(["delete", "concepts/gone", "--json"], home).stdout)
    assert delr["deleted_at"]

    assert json.loads(_cli(["list", "--json"], home).stdout)["count"] == 0  # hidden
    assert json.loads(_cli(["list", "--include-deleted", "--json"], home).stdout)["count"] == 1

    rr = _cli(["restore", "concepts/gone", "--json"], home)
    assert rr.returncode == 0, rr.stderr
    assert json.loads(rr.stdout)["deleted_at"] is None
    assert json.loads(_cli(["list", "--json"], home).stdout)["count"] == 1

    _cli(["delete", "concepts/gone", "--json"], home)
    pr = json.loads(_cli(["prune", "--older-than", "0", "--json"], home).stdout)
    assert pr["pruned"] == 1
    assert json.loads(_cli(["list", "--include-deleted", "--json"], home).stdout)["count"] == 0
    assert json.loads(_cli(["stats", "--json"], home).stdout)["pages"] == 0  # hard-deleted


# ------------------------------------------------------------------ integration: export/import round-trip + idempotence

def test_export_import_roundtrip_idempotent(tmp_path):
    home, root = _setup(tmp_path)
    _cli(["put", "concepts/a", "--json"], home, input="# A\naaa")
    _cli(["put", "projects/b", "--json"], home, input="# B\nbbb")

    expdir = tmp_path / "exp"
    ex = json.loads(_cli(["export", "--dir", str(expdir), "--json"], home).stdout)
    assert ex["exported"] == 2
    assert (expdir / "concepts" / "a.md").exists()
    assert (expdir / "projects" / "b.md").exists()

    home2 = _setup(tmp_path / "h2")[0]
    imp = json.loads(_cli(["import", str(expdir), "--json"], home2).stdout)
    assert imp["imported"] == 2 and imp["errors"] == []
    s1 = json.loads(_cli(["stats", "--json"], home2).stdout)
    imp2 = json.loads(_cli(["import", str(expdir), "--json"], home2).stdout)
    s2 = json.loads(_cli(["stats", "--json"], home2).stdout)
    assert s1["pages"] == 2 and s2["pages"] == 2  # delta 0 on re-import


def test_reimport_unchanged_preserves_chunks_and_embeddings(tmp_path):
    """A no-op re-import must NOT re-chunk: upsert_page always rebuilds chunks
    (delete + insert with embed_model NULL), which would wipe every vec0
    embedding on the page and force a paid re-embed on every nightly run."""
    import sqlite3

    home, root = _setup(tmp_path)
    src = tmp_path / "src"
    (src / "concepts").mkdir(parents=True)
    (src / "concepts" / "a.md").write_text(
        "---\ntype: concept\ntitle: A\n---\n\n# A\nbody text\n", encoding="utf-8")

    out1 = json.loads(_cli(["import", str(src), "--json"], home).stdout)
    assert out1["imported"] == 1 and out1["unchanged"] == 0

    conn = sqlite3.connect(str(home / ".irminsul" / "irminsul.db"))
    before = [r[0] for r in conn.execute("SELECT id FROM chunks ORDER BY id")]
    conn.execute("UPDATE chunks SET embed_model = 'test-model'")  # as `embed` would
    conn.commit()

    out2 = json.loads(_cli(["import", str(src), "--json"], home).stdout)
    assert out2["imported"] == 0 and out2["unchanged"] == 1

    after = [r[0] for r in conn.execute("SELECT id FROM chunks ORDER BY id")]
    assert after == before  # same rows, not rebuilt
    assert conn.execute("SELECT count(*) FROM chunks WHERE embed_model IS NULL").fetchone()[0] == 0
    conn.close()


def test_import_skips_non_allowlisted(tmp_path):
    home, root = _setup(tmp_path)
    src = tmp_path / "src"
    (src / "concepts").mkdir(parents=True)
    (src / "admin").mkdir(parents=True)
    (src / "concepts" / "ok.md").write_text("# ok\n", encoding="utf-8")
    (src / "admin" / "skip.md").write_text("# skip\n", encoding="utf-8")
    imp = json.loads(_cli(["import", str(src), "--json"], home).stdout)
    assert imp["imported"] == 1
    assert imp["skipped"] == 1
    assert imp["errors"][0]["file"] == "admin/skip.md"


def test_import_reports_bad_slug_files_and_atomic(tmp_path):
    # a filename that fails slug validation must land in `errors`, not kill
    # the batch with an uncaught SlugError (exit 2); good files still import
    home, root = _setup(tmp_path)
    src = tmp_path / "src"
    (src / "concepts").mkdir(parents=True)
    (src / "concepts" / "Bad Slug!.md").write_text("# bad\n", encoding="utf-8")
    (src / "concepts" / "good.md").write_text("# good\n", encoding="utf-8")
    imp = json.loads(_cli(["import", str(src), "--json"], home).stdout)
    assert imp["imported"] == 1 and imp["skipped"] == 1
    assert imp["errors"][0]["file"] == "concepts/Bad Slug!.md"
    g = json.loads(_cli(["get", "concepts/good", "--json"], home).stdout)
    assert "# good" in g["content"]


# ------------------------------------------------------------------ integration: backup/recover

def test_backup_recover(tmp_path):
    home, root = _setup(tmp_path)
    _cli(["put", "concepts/snap", "--no-embed", "--json"], home, input="ORIGINAL")
    bk = json.loads(_cli(["backup", "--keep", "2", "--json"], home).stdout)
    snap = Path(bk["snapshot"])
    assert snap.exists()

    # FTS triggers make keyword search live, and it must survive re-put
    # (chunk delete+insert round-trips the trigger trio).
    _cli(["put", "concepts/snap", "--no-embed", "--json"], home, input="ORIGINAL")
    d = json.loads(_cli(["doctor", "--json"], home).stdout)
    assert d["ok"] is True
    assert d["checks"]["stale_fts"] == 0
    assert d["checks"]["stale_embeds"] >= 1  # embeddings pending -> informational

    _cli(["put", "concepts/snap", "--json"], home, input="CHANGED")
    assert "CHANGED" in json.loads(_cli(["get", "concepts/snap", "--json"], home).stdout)["content"]

    # without --yes: fail closed
    deny = _cli(["recover", str(snap), "--json"], home)
    assert deny.returncode == 1

    rc = _cli(["recover", str(snap), "--yes", "--json"], home)
    assert rc.returncode == 0, rc.stderr
    assert "ORIGINAL" in json.loads(_cli(["get", "concepts/snap", "--json"], home).stdout)["content"]

    # rotation: 3 more backups, keep 2 -> at most 2 snapshots
    for _ in range(3):
        _cli(["backup", "--keep", "2", "--json"], home)
    snaps = sorted((home / ".irminsul" / "backups").glob("irminsul-*.db"))
    assert len(snaps) <= 2


# ------------------------------------------------------------------ Phase 3: link writer + page-granular armor

def test_put_writes_edges_body_and_frontmatter_merge(tmp_path):
    home, _ = _setup(tmp_path)
    fm = ("---\ntype: note\nlinks:\n  - concepts/declared\n  - concepts/both\n---\n\n"
          "Body mentions [[concepts/both]] and [[concepts/inline]].\n")
    r = _cli(["put", "projects/a", "--json"], home, input=fm)
    assert r.returncode == 0, r.stderr
    assert "invalid_links" not in json.loads(r.stdout)
    g = json.loads(_cli(["graph", "projects/a", "--json"], home).stdout)
    out = {o["dst_slug"]: o for o in g["outgoing"]}
    assert out["concepts/inline"]["via"] == ["body"]
    assert out["concepts/declared"]["via"] == ["frontmatter"]
    assert out["concepts/both"]["via"] == ["body", "frontmatter"]  # one row, merged


def test_declared_only_link_survives(tmp_path):
    """frontmatter links are NOT derived from body [[...]] — a declared-only
    relationship must survive even when prose never mentions the target."""
    home, _ = _setup(tmp_path)
    fm = "---\ntype: hub\nlinks:\n  - concepts/never-inline\n---\n\nonly prose here\n"
    _cli(["put", "projects/hub", "--json"], home, input=fm)
    g = json.loads(_cli(["graph", "projects/hub", "--json"], home).stdout)
    assert any(o["dst_slug"] == "concepts/never-inline" for o in g["outgoing"])


def test_reput_replaces_all_page_edges(tmp_path):
    home, _ = _setup(tmp_path)
    _cli(["put", "projects/net", "--json"], home, input="See [[concepts/foo]].\n")
    _cli(["put", "projects/net", "--json"], home, input="Edited, now links [[concepts/bar]].\n")
    g = json.loads(_cli(["graph", "projects/net", "--json"], home).stdout)
    dsts = {o["dst_slug"] for o in g["outgoing"]}
    assert "concepts/foo" not in dsts and "concepts/bar" in dsts


def test_hard_delete_cleans_incoming_and_outgoing(tmp_path):
    home, _ = _setup(tmp_path)
    _cli(["put", "projects/a", "--json"], home, input="points to [[concepts/target]]\n")
    _cli(["put", "concepts/target", "--json"], home, input="target body\n")
    _cli(["delete", "concepts/target", "--json"], home)
    _cli(["prune", "--older-than", "0", "--json"], home)
    g = json.loads(_cli(["graph", "projects/a", "--json"], home).stdout)
    assert all(o["dst_slug"] != "concepts/target" for o in g["outgoing"])


def test_soft_delete_restore_keeps_edges(tmp_path):
    home, _ = _setup(tmp_path)
    _cli(["put", "projects/a", "--json"], home, input="links to [[concepts/t]]\n")
    _cli(["put", "concepts/t", "--json"], home, input="t body\n")
    _cli(["delete", "concepts/t", "--json"], home)
    # soft delete cleans NOTHING — edges must survive so restore stays valid
    g = json.loads(_cli(["graph", "projects/a", "--json"], home).stdout)
    assert any(o["dst_slug"] == "concepts/t" for o in g["outgoing"])
    _cli(["restore", "concepts/t", "--json"], home)
    g2 = json.loads(_cli(["graph", "concepts/t", "--json"], home).stdout)
    assert [i["src_slug"] for i in g2["incoming"]] == ["projects/a"]


def test_dangling_links_stored_raw_and_doctor_counts(tmp_path):
    home, _ = _setup(tmp_path)
    _cli(["put", "projects/b", "--json"], home, input="points at [[concepts/missing]]\n")
    g = json.loads(_cli(["graph", "projects/b", "--json"], home).stdout)
    assert any(o["dst_slug"] == "concepts/missing" for o in g["outgoing"])
    d = json.loads(_cli(["doctor", "--json"], home).stdout)
    assert d["ok"] is True  # dangling is informational, not structural
    assert d["checks"]["dangling_links"] == 1


def test_invalid_link_targets_reported_not_stored(tmp_path):
    home, _ = _setup(tmp_path)
    fm = ("---\ntype: note\nlinks:\n  - bad space\n  - ../evil\n---\n\n"
          "see [[another bad target]] and [[good/one]].\n")
    r = _cli(["put", "projects/c", "--json"], home, input=fm)
    assert r.returncode == 0, r.stderr
    d = json.loads(r.stdout)
    assert set(d["invalid_links"]) == {"bad space", "../evil", "another bad target"}
    g = json.loads(_cli(["graph", "projects/c", "--json"], home).stdout)
    assert [o["dst_slug"] for o in g["outgoing"]] == ["good/one"]  # only valid stored


# ------------------------------------------------------------------ Phase 3: updated hybrid

def test_updated_hybrid_honors_and_never_rewinds(tmp_path):
    home, _ = _setup(tmp_path)
    _cli(["put", "projects/u", "--json"], home,
         input="---\nupdated: 2026-01-01 10:00:00\n---\n\nbody one\n")
    assert json.loads(_cli(["get", "projects/u", "--json"], home).stdout)["updated"] \
        == "2026-01-01 10:00:00"
    # older re-put must NOT rewind the stored updated
    _cli(["put", "projects/u", "--json"], home,
         input="---\nupdated: 2025-06-01 00:00:00\n---\n\nbody two\n")
    assert json.loads(_cli(["get", "projects/u", "--json"], home).stdout)["updated"] \
        == "2026-01-01 10:00:00"
    # newer incoming moves it up
    _cli(["put", "projects/u", "--json"], home,
         input="---\nupdated: 2026-08-01 00:00:00\n---\n\nbody three\n")
    assert json.loads(_cli(["get", "projects/u", "--json"], home).stdout)["updated"] \
        == "2026-08-01 00:00:00"
    # no frontmatter -> stamped now (fresh, past every explicit value)
    _cli(["put", "projects/u", "--json"], home, input="plain stdin body\n")
    assert json.loads(_cli(["get", "projects/u", "--json"], home).stdout)["updated"] \
        > "2026-08-01 00:00:00"


def test_import_wires_updated_and_links(tmp_path):
    home, _ = _setup(tmp_path)
    td = tmp_path / "tree"
    (td / "concepts").mkdir(parents=True)
    (td / "concepts" / "hub.md").write_text(
        "---\nupdated: 2026-01-01 10:00:00\nlinks:\n  - projects/related\n---\n"
        "\nsee [[concepts/inline]] too\n", encoding="utf-8")
    out = json.loads(_cli(["import", str(td), "--json"], home).stdout)
    assert out["imported"] == 1 and "invalid_links" not in out
    assert json.loads(_cli(["get", "concepts/hub", "--json"], home).stdout)["updated"] \
        == "2026-01-01 10:00:00"
    gr = json.loads(_cli(["graph", "concepts/hub", "--json"], home).stdout)
    via = {o["dst_slug"]: o["via"] for o in gr["outgoing"]}
    assert via["projects/related"] == ["frontmatter"]
    assert via["concepts/inline"] == ["body"]


def test_graph_missing_slug_returns_exists_false(tmp_path):
    home, _ = _setup(tmp_path)
    r = _cli(["graph", "concepts/never-created", "--json"], home)
    assert r.returncode == 0
    d = json.loads(r.stdout)
    assert d["exists"] is False and d["outgoing"] == [] and d["incoming"] == []
    # malformed slug -> user error, exit 1
    r2 = _cli(["graph", "Bad Slug", "--json"], home)
    assert r2.returncode == 1


# ------------------------------------------------------------------ frontmatter fidelity (v4)

def test_put_stores_frontmatter_remainder_v4(tmp_path):
    home, _ = _setup(tmp_path)
    extra = "---\ntype: note\ntitle: T\naliases: [old, x]\nstatus: draft\ncaptured_at: 2026-01-01\n---\n\nbody\n"
    out = json.loads(_cli(["put", "concepts/extra", "--json"], home, input=extra).stdout)
    assert "dropped_keys" not in out  # D2: report-only loss surface removed
    fm = out["frontmatter"]
    assert fm["captured_at"] == "2026-01-01" and fm["status"] == "draft"  # verbatim
    assert "aliases" in fm  # inline list parsed as scalar string (parser ceiling, preserved as-is)
    assert "type" not in fm and "title" not in fm  # consumed keys excluded
    # clean frontmatter -> no frontmatter key at all (additive-optional, no noise)
    clean = json.loads(_cli(["put", "concepts/clean", "--json"], home,
                            input="---\ntype: project\ntags:\n  - x\n---\n\nbody\n").stdout)
    assert "frontmatter" not in clean


def test_import_reports_frontmatter_remainder_v4(tmp_path):
    home, _ = _setup(tmp_path)
    td = tmp_path / "tree"
    (td / "concepts").mkdir(parents=True)
    (td / "concepts" / "a.md").write_text(
        "---\ntags:\n  - x\naliases: [y]\n---\n\nhello\n", encoding="utf-8")
    out = json.loads(_cli(["import", str(td), "--json"], home).stdout)
    assert "dropped" not in out  # D2
    assert out["frontmatter"] == [{"file": "concepts/a.md", "keys": ["aliases"]}]
