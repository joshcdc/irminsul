"""Phase 1 — frontmatter + import (idempotent slug-upsert) / export (DB -> md)."""

from __future__ import annotations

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


def build_frontmatter(type="note", title=None, created=None, updated=None, tags=()) -> str:
    lines = ["---", f"type: {type or 'note'}"]
    if title:
        lines.append(f"title: {title}")
    lines.append(f"created: {created}")
    lines.append(f"updated: {updated}")
    tags = list(tags)
    if tags:
        lines.append("tags:")
        lines.extend(f"  - {t}" for t in tags)
    lines.append("---")
    return "\n".join(lines) + "\n\n"


def slug_from_rel(rel: Path) -> str:
    return str(rel).replace("\\", "/")[:-3] if str(rel).endswith(".md") else str(rel).replace("\\", "/")


def import_dir(conn, root, allowed=None, dry_run: bool = False,
               max_file_bytes: int | None = None) -> dict:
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
    errors = []
    dropped = []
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
        dkeys = sorted(set(meta) - FRONTMATTER_KEYS)
        if dkeys:
            dropped.append({"file": rel.as_posix(), "keys": dkeys})
        lr = {}
        pages.upsert_page(conn, slug, body, commit=False,
                          type=meta.get("type", "note"),
                          title=meta.get("title"),
                          created=meta.get("created"),
                          updated=meta.get("updated"),
                          tags=meta.get("tags") or [],
                          links=coerce_list(meta.get("links")),
                          report=lr)
        if lr.get("invalid_links"):
            invalid.append({"file": rel.as_posix(), "targets": lr["invalid_links"]})
        imported += 1
    conn.commit()  # one atomic transaction for the whole batch
    res = {"imported": imported, "skipped": len(errors), "errors": errors}
    if dropped:
        res["dropped"] = dropped  # report-only: keys parsed but not consumed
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
        "SELECT id, slug, type, title, created, updated, content_md FROM pages"
        " WHERE deleted_at IS NULL ORDER BY slug"
    ).fetchall()
    for row in rows:
        raw_dest = out_r / Path(str(row["slug"]).replace("/", os.sep) + ".md")
        dest = ensure_under_root(raw_dest, out_r)  # reject .. escape + planted junction
        dest.parent.mkdir(parents=True, exist_ok=True)
        fm = build_frontmatter(
            type=row["type"], title=row["title"],
            created=row["created"], updated=row["updated"],
            tags=pages.tags_for(conn, row["id"]),
        )
        dest.write_text(fm + (row["content_md"] or ""), encoding="utf-8")
        n += 1
    return {"exported": n, "dir": str(out)}
