"""Phase 5 (D1) — adversarial path-safety tests.

Decision 1 (docs/phase5-security-ux.md): caller-handed paths (`put --file`,
`import <dir>`, `export --dir`) are TRUST BOUNDARIES — allowed anywhere.
Confinement applies to DERIVED paths: the import RECURSION may not escape the
named root (junction/symlink climb), and export destinations resolve under the
named output root even when a planted junction/symlink sits on the path.

These tests prove every escape class fails closed:
- ../ traversal and absolute-outside-root via derived paths
- symlink/junction escapes (planted markers redirecting reads/writes)
- UNC (\\\\server\\share) and device (\\\\.\\ , \\\\?\\ ) paths — always refused,
  even at trust boundaries

Windows junctions (mklink /j) need no privileges; symlinks do. Use junctions
where links are needed, and skip-if-not-privileged for POSIX symlink variants.
"""

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from irminsul import db
from irminsul import io as kbio
from irminsul import pages
from irminsul.paths import PathUnsafeError, ensure_under_root, is_remote_or_device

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


def _make_dir_link(link: Path, target: Path):
    """Junction on Windows (no privileges needed); symlink elsewhere."""
    if sys.platform == "win32":
        r = subprocess.run(
            ["cmd", "/c", "mklink", "/j", str(link), str(target)],
            capture_output=True, text=True)
        assert r.returncode == 0, r.stderr
    else:
        link.symlink_to(target, target_is_directory=True)


def _make_file_link(link: Path, target: Path):
    """Symlink for a file; on Windows we fall back to a copied marker so the
    test still exercises the resolution path on unprivileged runners."""
    if sys.platform == "win32":
        r = subprocess.run(
            ["cmd", "/c", "mklink", str(link), str(target)],
            capture_output=True, text=True)
        assert r.returncode == 0, r.stderr
    else:
        link.symlink_to(target)


# ------------------------------------------------------------------ is_remote_or_device

@pytest.mark.parametrize("bad", [
    r"\\server\share\file.md",
    "//server/share/file.md",
    r"\\.\C:\file.md",
    r"\\?\C:\file.md",
])
def test_remote_device_detected(bad):
    assert is_remote_or_device(bad) is True


@pytest.mark.parametrize("ok", [
    r"C:\Users\me\file.md",
    "/home/me/file.md",
    "relative/file.md",
    r"relative\file.md",
    ".", "..", "./x.md",
])
def test_normal_paths_allowed(ok):
    assert is_remote_or_device(ok) is False


# ------------------------------------------------------------------ ensure_under_root

def test_under_root_dotdot_escape_rejected(tmp_path):
    root = tmp_path / "vault"
    root.mkdir()
    with pytest.raises(PathUnsafeError):
        ensure_under_root(root / "../topsecret", root)


def test_under_root_absolute_escape_rejected(tmp_path):
    root = tmp_path / "vault"
    root.mkdir()
    outside = tmp_path / "elsewhere"
    with pytest.raises(PathUnsafeError):
        ensure_under_root(outside, root)


def test_under_root_inner_ok(tmp_path):
    root = tmp_path / "vault"
    (root / "a" / "b").mkdir(parents=True)
    (root / "a" / "b" / "x.md").write_text("x")
    got = ensure_under_root(root / "a" / "b" / "x.md", root)
    assert got == (root / "a" / "b" / "x.md").resolve()


def test_under_root_junction_escape_rejected(tmp_path):
    """A junction planted INSIDE the root pointing outside must be refused."""
    root = tmp_path / "vault"
    root.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    _make_dir_link(root / "leak", outside)
    with pytest.raises(PathUnsafeError):
        ensure_under_root(root / "leak" / "secret.md", root)


# ------------------------------------------------------------------ export: junction at dest

def test_export_through_junction_dir_rejected(tmp_path):
    """Exporting a page whose destination is behind a junction pointing outside
    the output root must fail closed (write-through-junction protection)."""
    home, root = _setup(tmp_path)
    r = _cli(["put", "concepts/ok", "--no-embed", "--json"], home, input="hi")
    assert r.returncode == 0, r.stderr

    out = tmp_path / "out"
    out.mkdir()
    outside = tmp_path / "elsewhere"
    outside.mkdir()
    _make_dir_link(out / "concepts", outside)  # planted junction at the dest subdir

    # in-process so we can assert the exact exception + that NO file was written
    conn = db.connect(Path(home) / ".irminsul" / "irminsul.db")
    db.load_vec(conn)
    db.migrate(conn)
    with pytest.raises(PathUnsafeError):
        kbio.export_dir(conn, str(out))
    assert list((outside).rglob("*.md")) == []  # nothing leaked outside
    conn.close()


# ------------------------------------------------------------------ import: junction escape in recursion

def test_import_skips_junction_escape_or_refuses(tmp_path):
    """A junction planted inside the import tree pointing outside must either
    be refused or absent from the scan — never read through."""
    home, _ = _setup(tmp_path)
    src = tmp_path / "src"
    (src / "concepts").mkdir(parents=True)
    (src / "concepts" / "good.md").write_text("---\ntitle: good\n---\nbody")
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "evil.md").write_text("secret content")
    _make_dir_link(src / "leak", outside)

    r = _cli(["import", str(src), "--json"], home)
    assert r.returncode == 0, r.stderr
    body = r.stdout
    # good page imported; the leak junction's content refused (fail closed) —
    # import reports the escape in `errors`, never reads through it.
    assert '"imported": 1' in body
    assert '"skipped": 1' in body
    assert "escapes allowed root" in body
    # and nothing from /outside made it into the store
    r2 = _cli(["get", "leak/evil", "--json"], home)
    assert "page not found" in r2.stderr
    r3 = _cli(["get", "concepts/good", "--json"], home)
    assert r3.returncode == 0, r3.stderr


# ------------------------------------------------------------------ CLI adversarial gates

def test_cli_traversal_slug_rejected(tmp_path):
    home, root = _setup(tmp_path)
    for slug in ("../../etc/passwd", "a/../b", ".."):
        r = _cli(["get", slug, "--json"], home)
        assert r.returncode == 1, (slug, r.stdout, r.stderr)
        # exit 1 (user error) — fail closed on malformed slug


def test_cli_put_file_directory_refused(tmp_path):
    home, _ = _setup(tmp_path)
    r = _cli(["put", "concepts/x", "--file", str(tmp_path), "--json"], home)
    assert r.returncode == 1
    assert "directory" in r.stderr


@pytest.mark.skipif(sys.platform != "win32", reason="UNC/device namespaces are Windows-shaped")
def test_cli_put_file_remote_refused(tmp_path):
    home, _ = _setup(tmp_path)
    r = _cli(["put", "concepts/x", "--file", r"\\server\share\evil.md", "--json"], home)
    assert r.returncode == 1
    assert "remote" in r.stderr


@pytest.mark.skipif(sys.platform != "win32", reason="UNC/device namespaces are Windows-shaped")
def test_cli_import_remote_dir_refused(tmp_path):
    home, _ = _setup(tmp_path)
    r = _cli(["import", r"\\server\share\kb"], home)
    assert r.returncode == 1
    assert "remote" in r.stderr


@pytest.mark.skipif(sys.platform != "win32", reason="UNC/device namespaces are Windows-shaped")
def test_backup_remote_dir_refused(tmp_path):
    """backup() refuses a remote/device backup dir at the function level."""
    from irminsul.backup import backup
    with pytest.raises(PathUnsafeError):
        backup(str(tmp_path / "x.db"), r"\\server\share\backups")


# ------------------------------------------------------------------ D4: resource caps

def test_put_max_chars_rejected(tmp_path):
    home, _ = _setup(tmp_path)
    big = "x" * 400_000  # > default put.max_chars 200k
    r = _cli(["put", "concepts/big", "--no-embed", "--json"], home, input=big)
    assert r.returncode == 1
    assert "put.max_chars" in r.stderr
    assert '"concepts/big"' not in r.stdout  # nothing stored


def test_put_normal_size_ok(tmp_path):
    home, _ = _setup(tmp_path)
    r = _cli(["put", "concepts/ok", "--no-embed", "--json"], home, input="small body")
    assert r.returncode == 0, r.stderr


def test_list_limit_clamped_by_config(tmp_path):
    home, _ = _setup(tmp_path)
    for i in range(5):
        r = _cli(["put", f"concepts/p{i}", "--no-embed", "--json"], home, input=f"body {i}")
        assert r.returncode == 0, r.stderr
    # cap the config to 2 via env (resolution: env > config > default)
    env = dict(os.environ)
    env["HOME"] = str(home)
    env["USERPROFILE"] = str(home)
    env["IRMINSUL_EMBED_PROVIDER"] = "fake"
    env["IRMINSUL_LIST_LIMIT"] = "2"
    r = subprocess.run(
        [sys.executable, "-m", "irminsul", "list", "--limit", "100", "--json"],
        capture_output=True, text=True, env=env, cwd=str(ROOT))
    assert r.returncode == 0, r.stderr
    body = r.stdout
    assert '"count": 2' in body  # clamped, not 100, not 5


def test_search_max_query_chars_rejected(tmp_path):
    home, _ = _setup(tmp_path)
    r = _cli(["put", "concepts/ok", "--no-embed", "--json"], home, input="body")
    assert r.returncode == 0, r.stderr
    big_q = "q" * 600  # > default search.max_query_chars 500
    r = _cli(["search", big_q, "--json"], home)
    assert r.returncode == 1
    assert "search.max_query_chars" in r.stderr


def test_import_max_file_bytes_skips_oversize(tmp_path):
    home, _ = _setup(tmp_path)
    src = tmp_path / "src"
    (src / "concepts").mkdir(parents=True)
    (src / "concepts" / "small.md").write_text("---\ntitle: small\n---\nok")
    (src / "concepts" / "giant.md").write_text("x" * 500_000)  # > default 200k bytes

    env = dict(os.environ)
    env["HOME"] = str(home)
    env["USERPROFILE"] = str(home)
    env["IRMINSUL_EMBED_PROVIDER"] = "fake"
    r = subprocess.run(
        [sys.executable, "-m", "irminsul", "import", str(src), "--json"],
        capture_output=True, text=True, env=env, cwd=str(ROOT))
    assert r.returncode == 0, r.stderr
    body = r.stdout
    assert '"imported": 1' in body
    assert '"skipped": 1' in body
    assert "max_file_bytes" in body
    # the error carries the stat() byte count (500000 > 200000) — proof the
    # size gate ran on stat, not on a post-read length check
    assert "500000 > 200000" in body


def test_import_refuses_oversize_before_reading(tmp_path, monkeypatch):
    """B1: import must refuse via stat() BEFORE calling read_text — an
    oversized file must never be loaded into memory. Patch read_text so it
    explodes if the giant file is ever opened."""
    src = tmp_path / "src"
    (src / "concepts").mkdir(parents=True)
    (src / "concepts" / "small.md").write_text("---\ntitle: small\n---\nok")
    (src / "concepts" / "giant.md").write_text("x" * 500_000)

    opened = []
    orig_read = Path.read_text

    def tracked(self, *a, **k):
        opened.append(str(self).replace("\\", "/"))
        assert "giant" not in str(self), "read_text() called on oversized file!"
        return orig_read(self, *a, **k)

    monkeypatch.setattr(Path, "read_text", tracked)
    conn = db.connect(tmp_path / "t.db")
    db.load_vec(conn)
    db.migrate(conn)
    res = kbio.import_dir(conn, str(src), allowed=None, max_file_bytes=200_000)
    conn.close()
    assert res["imported"] == 1
    assert res["skipped"] == 1
    assert "exceeds import.max_file_bytes" in res["errors"][0]["error"]
    assert not any("giant" in p for p in opened)  # never opened, never read


# ------------------------------------------------------------------ D5: env-only secrets

def test_config_set_refuses_unknown_secret_knob(tmp_path):
    home, _ = _setup(tmp_path)
    # No key-shaped knob exists in DEFAULTS -> setting one is structurally refused
    # (CLI verb is `config <key> <value>`, no set/get subcommands)
    r = _cli(["config", "embed.api_key", "sk-fake"], home)
    assert r.returncode == 1
    assert "unknown knob" in r.stderr
    r = _cli(["config", "embed.api_key"], home)
    assert r.returncode == 1
    assert "unknown knob" in r.stderr


def test_config_get_all_has_no_secret_values(tmp_path):
    home, _ = _setup(tmp_path)
    r = _cli(["config", "--json"], home)
    assert r.returncode == 0, r.stderr
    body = r.stdout
    # no key-shaped knobs exposed; every printed value is a knob value
    assert "api_key" not in body
    assert "token" not in body
    assert "secret" not in body


def test_doctor_reports_key_presence_name_only(tmp_path):
    home, _ = _setup(tmp_path)
    env = dict(os.environ)
    env["HOME"] = str(home)
    env["USERPROFILE"] = str(home)
    env["IRMINSUL_EMBED_PROVIDER"] = "voyage"
    # neutralize the project .env loader so it can't inject VOYAGE_API_KEY
    env["IRMINSUL_ENV_FILE"] = str(tmp_path / "nonexistent.env")
    env.pop("VOYAGE_API_KEY", None)
    # no VOYAGE_API_KEY in env -> doctor reports key_set:false (readiness, not ok-fail)
    r = subprocess.run(
        [sys.executable, "-m", "irminsul", "doctor", "--json"],
        capture_output=True, text=True, env=env, cwd=str(ROOT))
    assert r.returncode == 0, r.stderr  # structural ok stays green; hint is informational
    body = r.stdout
    assert '"key_set": false' in body
    assert "VOYAGE_API_KEY" in body  # name is fine
    assert "sk-" not in body         # value never present
    # with a key set, doctor reports presence — but never echoes the value
    env["VOYAGE_API_KEY"] = "sk-super-secret-123"
    r = subprocess.run(
        [sys.executable, "-m", "irminsul", "doctor", "--json"],
        capture_output=True, text=True, env=env, cwd=str(ROOT))
    assert r.returncode == 0, r.stderr
    assert '"key_set": true' in r.stdout
    assert "sk-super-secret" not in r.stdout  # presence only, value never leaks
    assert "sk-super-secret" not in r.stderr


# ------------------------------------------------------------------ content-free logs

def test_safe_exc_strips_httpx_payload():
    """HTTPStatusError str() includes the response body — safe_exc must not."""
    import httpx
    from irminsul.safeerr import safe_exc
    req = httpx.Request("POST", "https://api.voyageai.com/v1/embeddings")
    # a 400 whose body echoes chunk text back at us
    resp = httpx.Response(400, request=req, text='{"error": "expected a string: "my password is hunter2""}')
    err = httpx.HTTPStatusError("bad", request=req, response=resp)
    out = safe_exc(err)
    assert "hunter2" not in out
    assert "status=400" in out
    assert "embeddings" in out  # request target of record is fine (metadata)


def test_safe_exc_keeps_authored_type_and_caps_message():
    from irminsul.safeerr import safe_exc
    assert safe_exc(ValueError("VOYAGE_API_KEY not set")) == (
        "ValueError: VOYAGE_API_KEY not set")
    long = safe_exc(ValueError("x" * 10_000))
    assert len(long) < 300


def test_search_embed_failure_warning_is_metadata_only(tmp_path):
    """Force the vector leg to fail via provider=fake-with-error substitute is
    not reachable via CLI; instead assert the *wiring*: a run with provider
    pointing at an unreachable base_url produces warnings of shape
    {leg, error} where error never contains the query text."""
    home, _ = _setup(tmp_path)
    _cli(["put", "concepts/ok", "--no-embed", "--json"], home, input="hello body")
    env = dict(os.environ)
    env["HOME"] = str(home)
    env["USERPROFILE"] = str(home)
    env["IRMINSUL_EMBED_PROVIDER"] = "voyage"
    env["VOYAGE_API_KEY"] = "sk-test"
    env["IRMINSUL_EMBED_API_BASE"] = "http://127.0.0.1:1"  # nothing listens -> connection error
    env["IRMINSUL_ENV_FILE"] = str(tmp_path / "nonexistent.env")
    env.pop("VOYAGE_API_KEY", None)
    env["VOYAGE_API_KEY"] = "sk-test"
    r = subprocess.run(
        [sys.executable, "-m", "irminsul", "search", "QUERYMARKER", "--json"],
        capture_output=True, text=True, env=env, cwd=str(ROOT))
    # keyword leg still returns results; embed failure becomes a warning
    assert r.returncode == 0, r.stderr
    obj = json.loads(r.stdout)
    # the contract echoes the query in its own field — that's documented shape
    assert obj["query"] == "QUERYMARKER"
    assert obj["leg"] in ("keyword",) or obj["warnings"]
    # every WARNING error is metadata-only: no payload, no query, no secrets
    for w in obj["warnings"]:
        for bad in ("QUERYMARKER", "127.0.0.1", "sk-test", "sk-"):
            assert bad not in w["error"]
    # and the key value never leaks anywhere (name may appear, value must not)
    assert "sk-test" not in r.stdout
    assert "sk-test" not in r.stderr


# ------------------------------------------------------------------ launcher (gate 8 / task 7)

_PWSH = shutil.which("powershell.exe") or shutil.which("pwsh")


def _run_launcher(home, powershell, psfile, outfile, args, expect_rc):
    script = (
        "$ErrorActionPreference = 'Continue'\n"
        f"$env:HOME = '{home}'; $env:USERPROFILE = '{home}'\n"
        "$env:IRMINSUL_EMBED_PROVIDER = 'fake'\n"
        "$env:IRMINSUL_ENV_FILE = Join-Path $env:HOME 'nonexistent.env'\n"
        f"& '{ROOT / 'scripts' / 'irminsul.ps1'}' {args} *> '{outfile}'\n"
        "exit $LASTEXITCODE\n"
    )
    Path(psfile).write_text(script, encoding="utf-8")
    r = subprocess.run([powershell, "-NoProfile", "-ExecutionPolicy", "Bypass",
                        "-File", psfile], capture_output=True, text=True,
                       env={**os.environ, "HOME": str(home), "USERPROFILE": str(home)},
                       timeout=180, cwd=str(ROOT))
    raw = Path(outfile).read_bytes() if Path(outfile).exists() else b""
    # PowerShell *> redirection writes UTF-16LE with BOM — decode accordingly
    try:
        out = raw.decode("utf-16") if raw[:2] in (b"\xff\xfe", b"\xfe\xff") else raw.decode("utf-8", errors="replace")
    except Exception:
        out = raw.decode("utf-8", errors="replace")
    # terminating errors (ErrorActionPreference=Stop inside the launcher) may
    # surface on the powershell process stderr rather than the redirect
    out = out + "\n" + r.stderr
    return r.returncode, out


@pytest.mark.skipif(not _PWSH, reason="PowerShell unavailable")
def test_launcher_green_gate_passes_through(tmp_path):
    home, root = _setup(tmp_path)
    _cli(["put", "concepts/hello", "--no-embed", "--json"], home, input="hi there")
    rc, out = _run_launcher(home, _PWSH, tmp_path / "l.ps1", tmp_path / "o.txt",
                            "search hello --json", 0)
    assert rc == 0, out
    assert '"results"' in out  # verbatim pass-through reached search


@pytest.mark.skipif(not _PWSH, reason="PowerShell unavailable")
def test_launcher_red_gate_refuses_broken_store(tmp_path):
    home, _ = _setup(tmp_path)
    db_file = Path(home) / ".irminsul" / "irminsul.db"
    db_file.unlink()  # break the store
    rc, out = _run_launcher(home, _PWSH, tmp_path / "l.ps1", tmp_path / "o.txt",
                            "search hello --json", 1)
    assert rc == 1
    assert "gate failed" in out or "unhealthy" in out