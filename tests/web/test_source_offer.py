"""Tests for AGPL-3.0 corresponding source archive packaging, `GET /source`, and UI links."""

from __future__ import annotations

import importlib.util
import io
import os
import re
import shutil
import tarfile
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from hub.frontend import mount_frontend

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
PACKAGE_SCRIPT = REPO_ROOT / "scripts" / "package-source.py"


def _load_packager():
    spec = importlib.util.spec_from_file_location("package_source", PACKAGE_SCRIPT)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_source_packager_allowlist_and_credential_isolation(tmp_path: Path):
    packager = _load_packager()

    # Copy minimal realistic allowlist + plant forbidden secrets/runtime/work/cache/archive files
    src_root = tmp_path / "repo"
    for dir_name in ("app", "hub", "web", "scripts"):
        shutil.copytree(REPO_ROOT / dir_name, src_root / dir_name)
    for fname in (
        "pyproject.toml",
        "uv.lock",
        "Dockerfile",
        "compose.yaml",
        ".dockerignore",
        ".gitignore",
        ".env.example",
        "README.md",
        "LICENSE",
        "THIRD_PARTY_NOTICES.md",
    ):
        shutil.copy2(REPO_ROOT / fname, src_root / fname)
    wf_dir = src_root / ".github" / "workflows"
    wf_dir.mkdir(parents=True)
    shutil.copy2(REPO_ROOT / ".github" / "workflows" / "image.yml", wf_dir / "image.yml")

    # Plant forbidden secrets, runtime artifacts, caches, work/outputs, and symlinks
    (src_root / ".env").write_text("HUB_MASTER_KEY=REAL_SECRET_DO_NOT_ARCHIVE\n", encoding="utf-8")
    (src_root / ".env.production").write_text("HUB_ADMIN_PASSWORD=REAL_PASSWORD\n", encoding="utf-8")
    (src_root / "secrets").mkdir()
    (src_root / "secrets" / "master.key").write_text("SECRET_KEY_BYTES\n", encoding="utf-8")
    (src_root / "data").mkdir()
    (src_root / "data" / "hub.db").write_bytes(b"SQLite format 3\x00")
    (src_root / "backups").mkdir()
    (src_root / "backups" / "backup.tar.gz").write_bytes(b"backup")
    (src_root / "work").mkdir()
    (src_root / "work" / "notes.md").write_text("internal work\n", encoding="utf-8")
    (src_root / "outputs").mkdir()
    (src_root / "outputs" / "status.md").write_text("output\n", encoding="utf-8")
    (src_root / "tests").mkdir()
    (src_root / "tests" / "test_dummy.py").write_text("assert True\n", encoding="utf-8")
    (src_root / "hub" / "__pycache__").mkdir(exist_ok=True)
    (src_root / "hub" / "__pycache__" / "main.cpython-313.pyc").write_bytes(b"\x00\x01")
    (src_root / "hub" / "leaked.key").write_text("should-never-appear", encoding="utf-8")
    (src_root / "app" / "leaked.db").write_bytes(b"db")
    (src_root / "app" / ".env.local").write_text("SECRET=1\n", encoding="utf-8")
    os.symlink("/etc/passwd", src_root / "hub" / "passwd-link")

    # Even when output resides inside an allowlisted directory with a non-.tar.gz suffix, exclude itself
    self_out = src_root / "scripts" / "self-output.bundle"
    archived = packager.build_source_archive(src_root, self_out)
    assert self_out.is_file() and self_out.stat().st_size > 0
    assert "scripts/self-output.bundle" not in archived

    with tarfile.open(self_out, mode="r:gz") as tf:
        members = tf.getmembers()
        names = {m.name for m in members}
        for m in members:
            assert not m.issym() and not m.islnk()

    # Required allowlist entries MUST be present
    for required in (
        "app/main.py",
        "app/LICENSE",
        "hub/main.py",
        "hub/frontend.py",
        "web/index.html",
        "web/vendor/dompurify/LICENSE",
        "pyproject.toml",
        "uv.lock",
        "Dockerfile",
        "compose.yaml",
        ".dockerignore",
        ".gitignore",
        ".env.example",
        "README.md",
        "LICENSE",
        "THIRD_PARTY_NOTICES.md",
        "scripts/package-source.py",
        ".github/workflows/image.yml",
    ):
        assert required in names, f"Missing expected allowlisted file: {required}"

    # Forbidden files/dirs MUST NOT be present
    for forbidden in (
        ".env",
        ".env.production",
        "secrets/master.key",
        "data/hub.db",
        "backups/backup.tar.gz",
        "work/notes.md",
        "outputs/status.md",
        "tests/test_dummy.py",
        "hub/__pycache__/main.cpython-313.pyc",
        "hub/leaked.key",
        "app/leaked.db",
        "app/.env.local",
        "hub/passwd-link",
        "scripts/self-output.bundle",
    ):
        assert forbidden not in names, f"Forbidden file leaked into source archive: {forbidden}"

    assert not any(n.startswith("scripts/tests/") for n in names)


def test_get_source_returns_404_when_missing_or_symlink(tmp_path: Path):
    dummy = FastAPI()
    missing = tmp_path / "missing-source.tar.gz"
    mount_frontend(dummy, web_dir=REPO_ROOT / "web", source_archive=missing)

    with TestClient(dummy) as client:
        assert client.get("/source").status_code == 404

    real_file = tmp_path / "real.txt"
    real_file.write_text("secret", encoding="utf-8")
    symlink_path = tmp_path / "symlink-source.tar.gz"
    os.symlink(real_file, symlink_path)

    dummy2 = FastAPI()
    mount_frontend(dummy2, web_dir=REPO_ROOT / "web", source_archive=symlink_path)
    with TestClient(dummy2) as client2:
        assert client2.get("/source").status_code == 404


def test_get_source_serves_fixed_archive_and_ui_links_present(tmp_path: Path):
    packager = _load_packager()
    out_tar = tmp_path / "gemini-hub-source.tar.gz"
    packager.build_source_archive(REPO_ROOT, out_tar)

    dummy = FastAPI()
    mount_frontend(dummy, web_dir=REPO_ROOT / "web", source_archive=out_tar)

    with TestClient(dummy) as client:
        res = client.get("/source")
        assert res.status_code == 200
        assert "application/gzip" in res.headers["content-type"]
        assert 'filename="gemini-hub-source.tar.gz"' in res.headers.get("content-disposition", "")
        assert res.headers.get("x-content-type-options") == "nosniff"
        assert res.content == out_tar.read_bytes()

        with tarfile.open(fileobj=io.BytesIO(res.content), mode="r:gz") as tf:
            names = {m.name for m in tf.getmembers()}
        assert "hub/frontend.py" in names
        assert "extension/manifest.json" in names
        assert "extension/popup.js" in names
        assert "scripts/package-extension.py" in names
        assert "LICENSE" in names
        assert ".env" not in names

        html_res = client.get("/")
        assert html_res.status_code == 200
        html = html_res.text
        # Link present both on auth shell (login/setup) and inside main workspace
        auth_section = html.split("<!-- Main Workspace -->", 1)[0]
        workspace_section = html.split("<!-- Main Workspace -->", 1)[1]
        assert re.search(r'<a\b[^>]*href="/source"', auth_section)
        assert re.search(r'<a\b[^>]*href="/source"', workspace_section)


def test_dockerfile_contains_optional_debian_mirror_and_source_build():
    dockerfile = (REPO_ROOT / "Dockerfile").read_text(encoding="utf-8")
    assert 'ARG DEBIAN_MIRROR=""' in dockerfile
    assert "scripts/package-source.py" in dockerfile
    assert "COPY --from=builder /tmp/gemini-hub-source.tar.gz /app/source/gemini-hub-source.tar.gz" in dockerfile
    assert "AllowInsecureRepositories" not in dockerfile
    assert "allow-unauthenticated" not in dockerfile
    assert "Verify-Peer=false" not in dockerfile


def _populate_minimal_source_tree(src_root: Path) -> None:
    for dir_name in ("app", "hub", "web", "scripts"):
        shutil.copytree(REPO_ROOT / dir_name, src_root / dir_name)
    for fname in (
        "pyproject.toml",
        "uv.lock",
        "Dockerfile",
        "compose.yaml",
        ".dockerignore",
        ".gitignore",
        ".env.example",
        "README.md",
        "LICENSE",
        "THIRD_PARTY_NOTICES.md",
    ):
        shutil.copy2(REPO_ROOT / fname, src_root / fname)
    wf_dir = src_root / ".github" / "workflows"
    wf_dir.mkdir(parents=True)
    shutil.copy2(REPO_ROOT / ".github" / "workflows" / "image.yml", wf_dir / "image.yml")


def test_source_packager_rejects_hardlinked_secret_name_and_contents(tmp_path: Path):
    packager = _load_packager()
    src_root = tmp_path / "repo"
    _populate_minimal_source_tree(src_root)

    secret_sentinel = b"SYNTHETIC_HARDLINK_SECRET_BYTES_998877\n"
    secrets_dir = src_root / "secrets"
    secrets_dir.mkdir()
    secret_file = secrets_dir / "master.key"
    secret_file.write_bytes(secret_sentinel)

    # Link excluded secret into allowlisted hub/ directory and optional root README.md
    linked_in_hub = src_root / "hub" / "linked-config.txt"
    os.link(secret_file, linked_in_hub)
    readme_path = src_root / "README.md"
    readme_path.unlink()
    os.link(secret_file, readme_path)

    assert linked_in_hub.lstat().st_nlink > 1
    out_tar = tmp_path / "out.tar.gz"
    archived = packager.build_source_archive(src_root, out_tar)

    assert "hub/linked-config.txt" not in archived
    assert "README.md" not in archived
    assert "hub/main.py" in archived
    assert "LICENSE" in archived

    with tarfile.open(out_tar, mode="r:gz") as tf:
        members = tf.getmembers()
        names = {m.name for m in members}
        assert "hub/linked-config.txt" not in names
        assert "README.md" not in names
        assert "secrets/master.key" not in names
        for member in members:
            assert not member.islnk() and not member.issym()
            fh = tf.extractfile(member)
            if fh is not None:
                assert secret_sentinel not in fh.read(), f"Hardlinked secret leaked into {member.name}"


def test_source_packager_fails_explicitly_on_hardlinked_required_file_and_toctou(tmp_path: Path, monkeypatch):
    packager = _load_packager()
    src_root = tmp_path / "repo"
    _populate_minimal_source_tree(src_root)

    # Required file with st_nlink > 1 MUST fail explicitly rather than silently omitting LICENSE
    license_path = src_root / "LICENSE"
    alias_path = tmp_path / "license-hardlink-alias"
    os.link(license_path, alias_path)
    assert license_path.lstat().st_nlink == 2

    out_tar = tmp_path / "should-not-exist.tar.gz"
    with pytest.raises(ValueError, match="st_nlink"):
        packager.build_source_archive(src_root, out_tar)
    assert not out_tar.exists()

    # Restore nlink == 1 on LICENSE, then test read-time fstat st_nlink > 1 TOCTOU guard
    alias_path.unlink()
    assert license_path.lstat().st_nlink == 1

    secret_file = tmp_path / "toctou-secret"
    secret_file.write_bytes(b"TOCTOU_SECRET_BYTES\n")
    late_link = src_root / "hub" / "late-link.py"
    late_link.write_bytes(b"# clean\n")

    orig_collect = packager.collect_allowlisted_files

    def _inject_hardlink_after_collect(root, output_path=None):
        entries = orig_collect(root, output_path)
        late_link.unlink()
        os.link(secret_file, late_link)
        return entries

    monkeypatch.setattr(packager, "collect_allowlisted_files", _inject_hardlink_after_collect)
    with pytest.raises(ValueError, match="st_nlink"):
        packager.build_source_archive(src_root, out_tar)
    assert not out_tar.exists()
