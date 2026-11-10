"""Phase 1 — frontmatter + import (idempotent slug-upsert) / export (DB -> md)."""

from __future__ import annotations

import json
import os
from pathlib import Path

from . import pages
from .paths import PathUnsafeError, ensure_under_root, is_remote_or_device

# Keys upsert_page actually consumes from frontmatter. Anything else the parser
# collects is REPORT-ONLY (surfaced in put/import output, never stored) — the
# schema has no drawers for foreign metadata and we don't pretend otherwise.
# `updated` (hybrid never-rewind) + `links` (frontmatter link source) joined the
# consumed set in Phase 3 (2026-08-28).
FRONTMATTER_KEYS = {"type", "title", "created", "updated", "tags", "links"}


def coerce_list(v):
    """Frontmatter values may parse as a str (single item) or list; normalize."""
    if not v:
        return []
    if isinstance(v, str):
        return [v]
    return list(v)


def split_meta(meta, created_aliases=(), updated_aliases=()):
    """Split parsed frontmatter into consumed values + the verbatim remainder.

    Phase 6 (D1): alias promotion is CONSUME. A key promoted into typed
    `created`/`updated` is excluded from the remainder and never re-emitted —
    export stays byte-stable. Everything else unknown is preserved verbatim.
    """
    aliases_used = set()
    created = meta.get("created") or None
    if not created:
        created, a = _first_of(meta, created_aliases)
        if a is not None:
            aliases_used.add(a)
    updated = meta.get("updated") or None
    if not updated:
        updated, a = _first_of(meta, updated_aliases)
        if a is not None:
            aliases_used.add(a)
    remainder = {k: v for k, v in meta.items()
                 if k not in FRONTMATTER_KEYS and k not in aliases_used}
    return {
        "created": created, "updated": updated,
        "type": meta.get("type", "note"), "title": meta.get("title"),
        "tags": meta.get("tags") or [], "links": meta.get("links"),
        "frontmatter": remainder or None,
    }


def _first_of(meta, aliases):
    """(value, key) of the first alias key present in meta (list order), else (None, None)."""
    for a in aliases or ():
        if a in meta:
            return meta[a], a
    return None, None


def parse_frontmatter(text: str):
    """Return (meta dict, body). Frontmatter must start/end on their own `---` line."""
    if not text.startswith("---"):
        return {}, text
    lines = text.splitlines()
    end = None
    for i, ln in enumerate(lines[1:], start=1):
        if ln.strip() == "---":
            end = i
            break
    if end is None:
        return {}, text
    meta = _parse_block(lines[1:end])
    body = "\n".join(lines[end + 1:]).lstrip("\n")
    return meta, body


def _parse_block(lines) -> dict:
    meta = {}
    i = 0
    while i < len(lines):
        ln = lines[i]
        stripped = ln.strip()
        if not stripped or stripped.startswith("#") or ":" not in ln:
            i += 1
            continue
        key, _, val = ln.partition(":")
        key, val = key.strip(), val.strip()
        if not val:
            items = []
            j = i + 1
            while j < len(lines) and lines[j].strip().startswith("-"):
                items.append(lines[j].strip()[1:].strip().strip('"').strip("'"))
                j += 1
            if items:
                meta[key] = items
                i = j
                continue
        meta[key] = val.strip('"').strip("'")
        i += 1
    return meta


def build_frontmatter(type="note", title=None, created=None, updated=None, tags=(),
                      frontmatter=None) -> str:
    """Canonical block (type/title/created/updated/tags) + the v4 remainder.

    Remainder flattened to parser fidelity (scalars `k: v`, lists `- item`) in
    SORTED-key order. D1: promoted aliases never appear here (consumed) — export
    is byte-stable by construction; key order in the source file cannot leak.
    """
    lines = ["---", f"type: {type or 'note'}"]
    if title:
        lines.append(f"title: {title}")
    lines.append(f"created: {created}")
    lines.append(f"updated: {updated}")
    tags = list(tags)
    if tags:
        lines.append("tags:")
        lines.extend(f"  - {t}" for t in tags)
    for k in sorted(frontmatter or {}):
        v = frontmatter[k]
        if isinstance(v, list):
            lines.append(f"{k}:")
            lines.extend(f"  - {x}" for x in v)
        else:
            lines.append(f"{k}: {v}")
    lines.append("---")
    return "\n".join(lines) + "\n\n"


def slug_from_rel(rel: Path) -> str:
    return str(rel).replace("\\", "/")[:-3] if str(rel).endswith(".md") else str(rel).replace("\\", "/")


def _incoming_unchanged(conn, row, *, body, type_, title, updated, tags, links,
                        frontmatter) -> bool:
    """True when re-importing this file would write byte-identical page state.

    WHY this matters: `upsert_page` ALWAYS rebuilds chunks (`_replace_chunks`
    deletes the old rows + their vec0 embeddings and reinserts with
    `embed_model NULL`). Importing an unchanged file therefore invalidates
    every chunk vector on the page and forces a paid re-embed. Without this
    guard a nightly `import <vault>` burns a full-vault embed every run.

    `updated` is honored as a metadata-only bump: an explicit NEWER `updated`
    from the file counts as a change (never-rewind guard still applies).
    """
    if row["deleted_at"]:
        return False  # revive must run
    if (row["content_md"] or "") != (body or ""):
        return False
    if (row["type"] or "note") != (type_ or "note"):
        return False
    if (row["title"] or None) != (title or None):
        return False
    fm_json = json.dumps(frontmatter, sort_keys=True, ensure_ascii=False) if frontmatter else None
    if (row["frontmatter"] or None) != fm_json:
        return False
    want_tags = sorted({t for t in ((x or "").strip().lower() for x in (tags or [])) if t})
    if want_tags != pages.tags_for(conn, row["id"]):
        return False
    want_links = sorted(set(coerce_list(links)))
    have_fm_links = sorted({r["dst_slug"] for r in conn.execute(
        "SELECT dst_slug FROM links WHERE src_page_id = ? AND via LIKE '%frontmatter%'",
        (row["id"],))})
    if want_links != have_fm_links:
        return False
    if updated is not None and row["updated"] and str(updated) > str(row["updated"]):
        return False
    return True



def import_dir(conn, root, allowed=None, dry_run: bool = False,
               max_file_bytes: int | None = None,
               created_aliases=(), updated_aliases=()) -> dict:
    """Batch slug-upsert ingest. IDEMPOTENT — re-runs overwrite in place.

    Files with frontmatter provide type/title/created/tags. Files outside the
    namespace allowlist are skipped (fail closed) and reported in `errors`.

    D1 path safety: `root` is an explicit trust boundary (caller handed it).
    The RECURSION is derived — every file the scanner yields must resolve
    inside the canonicalized root; a symlink/junction planted inside the tree
    pointing outside is refused (fail closed), never read.
    """
    root = Path(root)
    if is_remote_or_device(root):
        raise PathUnsafeError(f"remote/device import root refused: {root}")
    if not root.is_dir():
        raise FileNotFoundError(root)
    root_r = root.resolve()  # canonicalize once; everything derived is checked against THIS
    files = sorted(p for p in root_r.rglob("*.md"))
    imported = 0
    unchanged = 0
    errors = []
    frontmatter = []
    invalid = []
    for p in files:
        try:
            p_r = ensure_under_root(p, root_r)  # rejects .. climb AND junction escapes
        except PathUnsafeError as e:
            errors.append({"file": str(p), "error": str(e)})
            continue
        rel = p_r.relative_to(root_r)
        try:
            slug = pages.validate_slug(slug_from_rel(rel))
            pages.check_namespace(slug, allowed)
        except pages.SlugError as e:
            errors.append({"file": rel.as_posix(), "error": str(e)})
            continue
        if dry_run:
            imported += 1
            continue
        # D4: stat BEFORE read — the cap exists to stop an oversized file from
        # being loaded into memory at all (a 2 GB file must not cost 2 GB of
        # RAM before being refused). Read only after the size gate passes.
        if max_file_bytes is not None:
            size = p_r.stat().st_size
            if size > max_file_bytes:
                errors.append({"file": rel.as_posix(),
                               "error": f"exceeds import.max_file_bytes ({size} > {max_file_bytes})"})
                continue
        text = p_r.read_text(encoding="utf-8")
        meta, body = parse_frontmatter(text)
        part = split_meta(meta, created_aliases, updated_aliases)
        row = pages.get_page(conn, slug, include_deleted=True)
        if row is not None and _incoming_unchanged(
                conn, row, body=body, type_=part["type"], title=part["title"],
                updated=part["updated"], tags=part["tags"],
                links=coerce_list(part["links"]), frontmatter=part["frontmatter"]):
            unchanged += 1
            if part["frontmatter"]:
                frontmatter.append({"file": rel.as_posix(), "keys": sorted(part["frontmatter"])})
            continue
        lr = {}
        pages.upsert_page(conn, slug, body, commit=False,
                          type=part["type"], title=part["title"],
                          created=part["created"], updated=part["updated"],
                          tags=part["tags"], links=coerce_list(part["links"]),
                          frontmatter=part["frontmatter"], report=lr)
        if part["frontmatter"]:
            frontmatter.append({"file": rel.as_posix(), "keys": sorted(part["frontmatter"])})
        if lr.get("invalid_links"):
            invalid.append({"file": rel.as_posix(), "targets": lr["invalid_links"]})
        imported += 1
    conn.commit()  # one atomic transaction for the whole batch
    res = {"imported": imported, "unchanged": unchanged,
           "skipped": len(errors), "errors": errors}
    if frontmatter:
        res["frontmatter"] = frontmatter  # per-file remainder preserved (v4, ratified 2026-08-31)
    if invalid:
        res["invalid_links"] = invalid  # report-only: link targets rejected
    return res


def export_dir(conn, out_dir: str) -> dict:
    """DB -> markdown tree derived from slug prefixes (the human view).

    D1 path safety: `out` is an explicit trust boundary (caller handed it).
    Each DESTINATION is derived from a slug — even though slugs are validated
    (no ``..``), a marker file/symlink/junction planted at the destination
    could redirect the write outside. Resolve-then-check every destination
    against the canonicalized output root; fail closed (PathUnsafeError) on
    escape. Writes use the RESOLVED destination, never the raw string.
    """
    out = Path(out_dir)
    if is_remote_or_device(out):
        raise PathUnsafeError(f"remote/device export dir refused: {out}")
    out_r = out.resolve()
    out_r.mkdir(parents=True, exist_ok=True)
    n = 0
    rows = conn.execute(
        "SELECT id, slug, type, title, created, updated, content_md, frontmatter FROM pages"
        " WHERE deleted_at IS NULL ORDER BY slug"
    ).fetchall()
    for row in rows:
        raw_dest = out_r / Path(str(row["slug"]).replace("/", os.sep) + ".md")
        dest = ensure_under_root(raw_dest, out_r)  # reject .. escape + planted junction
        dest.parent.mkdir(parents=True, exist_ok=True)
        fm_raw = row["frontmatter"]
        fm = json.loads(fm_raw) if fm_raw else None
        text = build_frontmatter(
            type=row["type"], title=row["title"],
            created=row["created"], updated=row["updated"],
            tags=pages.tags_for(conn, row["id"]),
            frontmatter=fm,
        )
        dest.write_text(text + (row["content_md"] or ""), encoding="utf-8")
        n += 1
    return {"exported": n, "dir": str(out)}
