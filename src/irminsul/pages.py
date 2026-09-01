"""Phase 1 — slug-keyed page CRUD (put/get/list/stats/delete/restore/prune).

Invariants: slugs are identity (`put` upserts, re-put = 0 row growth); two write
paths only (`put` + `import`); soft delete with a recoverable window.
"""

from __future__ import annotations

import json
import re
from datetime import datetime, timezone

from . import chunk as chunking

SLUG_SEGMENT_RE = re.compile(r"^[a-z0-9][a-z0-9._-]*$")


class SlugError(ValueError):
    pass


def validate_slug(slug: str) -> str:
    """Per-segment charset: `/`-separated segments, each [a-z0-9][a-z0-9._-]*."""
    slug = (slug or "").strip().strip("/")
    if not slug:
        raise SlugError("empty slug")
    for seg in slug.split("/"):
        if seg in ("", ".", ".."):
            raise SlugError(f"invalid slug segment {seg!r} in {slug!r}")
        if not SLUG_SEGMENT_RE.match(seg):
            raise SlugError(
                f"invalid segment {seg!r} in {slug!r} — each segment must match "
                "[a-z0-9][a-z0-9._-]*"
            )
    return slug


def check_namespace(slug: str, allowed) -> str:
    """Top-level prefix must be in `namespace.allow` (kills namespace sprawl)."""
    if not allowed:
        return slug
    prefix = slug.split("/", 1)[0]
    if prefix not in allowed:
        raise SlugError(
            f"namespace {prefix!r} not in allowlist — use one of: "
            f"{', '.join(sorted(allowed))}"
        )
    return slug


WIKILINK_RE = re.compile(r"\[\[([^\]\|\n]+)\]\]")


def extract_wikilinks(text: str) -> list:
    """Inline [[target]] mentions in a body. Page-level scan — chunk-splitting
    can no longer break an edge because granularity is the page (Phase 3)."""
    if not text:
        return []
    return [m.group(1).strip() for m in WIKILINK_RE.finditer(text) if m.group(1).strip()]


def normalize_link_target(target: str):
    """Slug-candidate for a link target; None when empty/invalid. Lowercased +
    trimmed, but never namespace-checked here (targets may legitimately point
    anywhere)."""
    t = (target or "").strip().lower().strip("/")
    if not t:
        return None
    try:
        return validate_slug(t)
    except SlugError:
        return None


def replace_links(conn, page_id, body_targets, declared_targets, report=None) -> int:
    """Derive a page's edges from body [[wikilinks]] + frontmatter `links:`.

    Deletes ALL existing edges for the page (re-put armor), then inserts one
    row per (page, dst) relationship with a `via` marker. Invalid targets are
    reported via `report['invalid_links']` (report-only) and never stored.
    """
    conn.execute("DELETE FROM links WHERE src_page_id = ?", (page_id,))
    via_map: dict = {}
    invalid = []

    def feed(targets, source):
        for t in targets or ():
            t = (t or "").strip()
            slug = normalize_link_target(t)
            if slug is None:
                invalid.append(t or "")
                continue
            via_map.setdefault(slug, set()).add(source)

    feed(body_targets, "body")
    feed(declared_targets, "frontmatter")
    n = 0
    for dst, via in via_map.items():
        v = ",".join(sorted(via))  # 'body' | 'frontmatter' | 'body,frontmatter'
        conn.execute(
            "INSERT INTO links(src_page_id, dst_slug, kind, via)"
            " VALUES (?, ?, 'wikilink', ?)",
            (page_id, dst, v))
        n += 1
    if report is not None and invalid:
        report["invalid_links"] = invalid
    return n


def outgoing_links(conn, page_id) -> list:
    return conn.execute(
        "SELECT dst_slug, kind, via FROM links WHERE src_page_id = ? ORDER BY dst_slug",
        (page_id,)).fetchall()


def incoming_links(conn, slug) -> list:
    return conn.execute(
        "SELECT DISTINCT p.slug AS src_slug FROM links l"
        " JOIN pages p ON p.id = l.src_page_id"
        " WHERE l.dst_slug = ? AND p.deleted_at IS NULL ORDER BY p.slug", (slug,)).fetchall()


def dangling_links(conn) -> int:
    """Edges whose dst_slug has no page at all (stored-raw policy; informational)."""
    return conn.execute(
        "SELECT count(*) FROM links l LEFT JOIN pages p ON p.slug = l.dst_slug"
        " WHERE p.id IS NULL").fetchone()[0]


def _now() -> str:
    # UTC, same format as SQLite datetime('now') for string comparisons.
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def get_page(conn, slug, include_deleted: bool = False):
    q = "SELECT * FROM pages WHERE slug = ?"
    if not include_deleted:
        q += " AND deleted_at IS NULL"
    return conn.execute(q, (slug,)).fetchone()


def upsert_page(conn, slug, content_md, *, type="note", title=None, created=None,
                updated=None, tags=None, links=None, frontmatter=None,
                chunk_size: int = 600, chunk_overlap: int = 60, report=None,
                commit: bool = True) -> int:
    """Write/overwrite a page by slug; re-chunk; revive if soft-deleted.

    `updated`: hybrid (Phase 3) — when provided it is honored with a
    never-rewind guard (`max(existing, incoming)`); when absent (stdin puts)
    it stamps `now`.
    `links`: frontmatter `links:` targets (list); body [[wikilinks]] are
    extracted from content_md automatically. `report`: dict that receives
    `invalid_links` (report-only) when link targets fail slug validation.
    `frontmatter` (v4): dict remainder of non-consumed keys, stored JSON
    (sort_keys) in `pages.frontmatter`; None clears/keeps NULL. Preservation
    only — never promoted into a typed column here.
    """
    slug = validate_slug(slug)
    now = _now()
    row = get_page(conn, slug, include_deleted=True)
    fm_json = json.dumps(frontmatter, sort_keys=True, ensure_ascii=False) if frontmatter else None
    if row is None:
        created = created or now
        eff_updated = updated or now
        cur = conn.execute(
            "INSERT INTO pages(slug, type, title, created, updated, content_md, frontmatter)"
            " VALUES (?, ?, ?, ?, ?, ?, ?)",
            (slug, type or "note", title, created, eff_updated, content_md, fm_json),
        )
        page_id = cur.lastrowid
    else:
        page_id = row["id"]
        keep_created = row["created"] or created or now
        eff_updated = now if updated is None else max(row["updated"], updated)
        conn.execute(
            "UPDATE pages SET type = ?, title = ?, created = ?, updated = ?,"
            " deleted_at = NULL, content_md = ?, frontmatter = ? WHERE id = ?",
            (type or "note", title, keep_created, eff_updated, content_md, fm_json, page_id),
        )
    _replace_chunks(conn, page_id, content_md, chunk_size, chunk_overlap)
    _replace_tags(conn, page_id, tags or [])
    replace_links(conn, page_id, extract_wikilinks(content_md), links, report=report)
    if commit:
        conn.commit()
    return page_id


def _replace_chunks(conn, page_id, content_md, size, overlap) -> None:
    _delete_chunks(conn, page_id)
    for seq, txt in enumerate(chunking.chunk_text(content_md, size=size, overlap=overlap)):
        conn.execute(
            "INSERT INTO chunks(page_id, seq, chunk_text, embed_model) VALUES (?, ?, ?, NULL)",
            (page_id, seq, txt),
        )


def _delete_chunks(conn, page_id) -> None:
    ids = [r["id"] for r in conn.execute("SELECT id FROM chunks WHERE page_id = ?", (page_id,))]
    if not ids:
        return
    marks = ",".join("?" * len(ids))
    # vec0 has no UPDATE; stale recompute is delete+insert (Phase 2).
    conn.execute(f"DELETE FROM chunk_embeddings WHERE chunk_id IN ({marks})", ids)
    # Link edges are page-granular now (Phase 3) — re-put armor lives in
    # replace_links (DELETE WHERE src_page_id = page), not here.
    # chunks_fts is kept in sync by the v2 triggers (chunks_ad handles DELETE) —
    # no direct FTS writes needed here.
    conn.execute(f"DELETE FROM chunks WHERE id IN ({marks})", ids)


def _replace_tags(conn, page_id, tags) -> None:
    conn.execute("DELETE FROM tags WHERE page_id = ?", (page_id,))
    # normalize + dedupe: re-put with duplicate tags must not grow rows
    norm = (t for t in ((tag or "").strip().lower() for tag in tags) if t)
    for t in dict.fromkeys(norm):
        conn.execute("INSERT INTO tags(page_id, tag) VALUES (?, ?)", (page_id, t))


def list_pages(conn, limit: int = 1000, include_deleted: bool = False):
    q = "SELECT id, slug, type, title, created, updated, deleted_at FROM pages"
    if not include_deleted:
        q += " WHERE deleted_at IS NULL"
    q += " ORDER BY slug LIMIT ?"
    return conn.execute(q, (limit,)).fetchall()


def soft_delete(conn, slug) -> dict:
    row = get_page(conn, slug, include_deleted=True)
    if row is None:
        raise KeyError(slug)
    if row["deleted_at"]:
        return {"slug": slug, "deleted_at": row["deleted_at"]}
    now = _now()
    conn.execute("UPDATE pages SET deleted_at = ? WHERE id = ?", (now, row["id"]))
    conn.commit()
    return {"slug": slug, "deleted_at": now}


def restore(conn, slug) -> dict:
    row = get_page(conn, slug, include_deleted=True)
    if row is None:
        raise KeyError(slug)
    conn.execute("UPDATE pages SET deleted_at = NULL WHERE id = ?", (row["id"],))
    conn.commit()
    return {"slug": slug, "deleted_at": None}


def prune(conn, older_than_hours: float = 72) -> int:
    """Permanently purge soft-deleted pages (+ their chunks/embeddings/tags/links).

    Uses `<=` (inclusive cutoff): a page deleted in the same second as the
    cutoff IS beyond the window (matching-now rows must still be collectible).
    """
    rows = conn.execute(
        "SELECT id FROM pages WHERE deleted_at IS NOT NULL"
        " AND deleted_at <= datetime('now', ?)",
        (f"-{float(older_than_hours):g} hours",),
    ).fetchall()
    for r in rows:
        _hard_delete(conn, r["id"])
    conn.commit()
    return len(rows)


def _hard_delete(conn, page_id) -> None:
    ids = [r["id"] for r in conn.execute("SELECT id FROM chunks WHERE page_id = ?", (page_id,))]
    if ids:
        marks = ",".join("?" * len(ids))
        conn.execute(f"DELETE FROM chunk_embeddings WHERE chunk_id IN ({marks})", ids)
        # FTS stays in sync via the chunks_ad trigger.
        conn.execute(f"DELETE FROM chunks WHERE id IN ({marks})", ids)
    conn.execute("DELETE FROM tags WHERE page_id = ?", (page_id,))
    # Page-granular edge armor (Phase 3): a dead page must not leave edges behind
    # on EITHER side — outgoing (as source) and incoming (as target). Slug is
    # read before the page row dies.
    conn.execute("DELETE FROM links WHERE src_page_id = ?", (page_id,))
    slug = conn.execute("SELECT slug FROM pages WHERE id = ?", (page_id,)).fetchone()
    if slug:
        conn.execute("DELETE FROM links WHERE dst_slug = ?", (slug["slug"],))
    conn.execute("DELETE FROM pages WHERE id = ?", (page_id,))


def tags_for(conn, page_id) -> list:
    return [r["tag"] for r in conn.execute(
        "SELECT tag FROM tags WHERE page_id = ? ORDER BY tag", (page_id,))]


def stats(conn) -> dict:
    pages = conn.execute("SELECT count(*) FROM pages").fetchone()[0]
    active = conn.execute("SELECT count(*) FROM pages WHERE deleted_at IS NULL").fetchone()[0]
    chunks = conn.execute("SELECT count(*) FROM chunks").fetchone()[0]
    tags = conn.execute("SELECT count(*) FROM tags").fetchone()[0]
    return {"pages": pages, "active": active, "deleted": pages - active,
            "chunks": chunks, "tags": tags}
