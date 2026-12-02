"""Tests for deterministic allowlisted extension ZIP packaging, source archive, and Dockerfile."""

from __future__ import annotations

import importlib.util
import io
import json
import os
import shutil
import subprocess
import tarfile
import zipfile
from pathlib import Path

import pytest

from hub.extension_archive import (
    ALLOWED_EXTENSION_FILES,
    ARCHIVE_ROOT_DIR,
    build_extension_zip,
    build_extension_zip_bytes,
    list_extension_files,
)

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
PACKAGE_EXTENSION_SCRIPT = REPO_ROOT / "scripts" / "package-extension.py"
PACKAGE_SOURCE_SCRIPT = REPO_ROOT / "scripts" / "package-source.py"


def _load_module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_extension_zip_is_deterministic_allowlisted_and_excludes_secrets(tmp_path: Path):
    ext_fixture = tmp_path / "extension"
    shutil.copytree(REPO_ROOT / "extension", ext_fixture)

    # Plant forbidden/extra files inside extension fixture
    (ext_fixture / ".DS_Store").write_bytes(b"ds_store")
    (ext_fixture / ".env").write_text("SECRET=1\n", encoding="utf-8")
    (ext_fixture / "secret.key").write_text("SECRET_KEY\n", encoding="utf-8")
    (ext_fixture / "unlisted.js").write_text("console.log('bad')\n", encoding="utf-8")
    (ext_fixture / "extra_dir").mkdir()
    (ext_fixture / "extra_dir" / "evil.txt").write_text("bad\n", encoding="utf-8")

    out_zip = tmp_path / "gemini-hub-extension.zip"
    archived_names = build_extension_zip(ext_fixture, out_zip)
    bytes_first = out_zip.read_bytes()
    bytes_second = build_extension_zip_bytes(ext_fixture)
    assert bytes_first == bytes_second, "Extension ZIP output must be deterministic"

    expected_members = {f"{ARCHIVE_ROOT_DIR}/{rel}" for rel in ALLOWED_EXTENSION_FILES}
    assert set(archived_names) == expected_members
    assert list_extension_files(ext_fixture) == sorted(ALLOWED_EXTENSION_FILES)

    with zipfile.ZipFile(io.BytesIO(bytes_first), mode="r") as zf:
        names = zf.namelist()
        assert set(names) == expected_members
        assert len(names) == len(set(names))
        assert all("\\" not in n for n in names)

        manifest = json.loads(zf.read(f"{ARCHIVE_ROOT_DIR}/manifest.json"))
        assert manifest["manifest_version"] == 3
        assert manifest["host_permissions"] == ["https://gemini.google.com/*"]
        for locale in ("zh_CN", "en"):
            msg = json.loads(zf.read(f"{ARCHIVE_ROOT_DIR}/_locales/{locale}/messages.json"))
            assert msg["extName"]["message"]
            assert msg["extDesc"]["message"]

        notice = zf.read(f"{ARCHIVE_ROOT_DIR}/NOTICE.txt").decode("utf-8")
        assert "MUSE2API Authors" in notice
        assert "AGPL-3.0" in notice
        assert zf.read(f"{ARCHIVE_ROOT_DIR}/LICENSE") == (REPO_ROOT / "LICENSE").read_bytes()


def test_extension_zip_rejects_symlinks_and_hardlinks(tmp_path: Path):
    ext_fixture = tmp_path / "extension"
    shutil.copytree(REPO_ROOT / "extension", ext_fixture)

    # Symlink on required member must fail closed
    manifest = ext_fixture / "manifest.json"
    real_target = tmp_path / "external_manifest.json"
    real_target.write_text('{"manifest_version": 3}', encoding="utf-8")
    manifest.unlink()
    os.symlink(real_target, manifest)

    with pytest.raises(ValueError, match="regular non-symlink"):
        build_extension_zip_bytes(ext_fixture)

    # Restore regular file, then test hardlink rejection
    manifest.unlink()
    shutil.copy2(REPO_ROOT / "extension" / "manifest.json", manifest)
    alias = tmp_path / "manifest_hardlink_alias"
    os.link(manifest, alias)
    with pytest.raises(ValueError, match="st_nlink"):
        build_extension_zip_bytes(ext_fixture)


def test_admin_extension_download_route_and_cli_packager(tmp_path: Path):
    from fastapi.testclient import TestClient

    from hub.config import HubSettings
    from hub.main import create_hub_app

    # 1. Valid app serves deterministic ZIP matching scripts/package-extension.py
    pkg_script = _load_module("package_extension", PACKAGE_EXTENSION_SCRIPT)
    assert callable(pkg_script.main)
    expected_zip = build_extension_zip_bytes(REPO_ROOT / "extension")

    cli_zip = tmp_path / "cli-extension.zip"
    cli_res = subprocess.run(
        ["python3", str(PACKAGE_EXTENSION_SCRIPT), "--root", str(REPO_ROOT / "extension"), "--output", str(cli_zip)],
        capture_output=True,
        text=True,
        check=True,
    )
    assert "[ok]" in cli_res.stdout
    assert cli_zip.read_bytes() == expected_zip

    cli_src = tmp_path / "cli-source.tar.gz"
    src_res = subprocess.run(
        ["python3", str(PACKAGE_SOURCE_SCRIPT), "--root", str(REPO_ROOT), "--output", str(cli_src), "--require-extension"],
        capture_output=True,
        text=True,
        check=True,
    )
    assert "[ok]" in src_res.stdout
    with tarfile.open(cli_src, mode="r:gz") as tf:
        src_names = {m.name for m in tf.getmembers()}
    assert "extension/manifest.json" in src_names
    assert "scripts/package-extension.py" in src_names

    settings = HubSettings(
        data_dir=tmp_path / "data1",
        master_key="test-master-key-for-extension-zip-route",
        admin_password="AdminPassword#123",
    )
    app = create_hub_app(settings=settings)
    with TestClient(app, raise_server_exceptions=False) as client:
        assert client.get("/api/admin/extension/download").status_code == 401
        login = client.post("/api/auth/login", json={"password": "AdminPassword#123"})
        assert login.status_code == 200

        dl = client.get("/api/admin/extension/download")
        assert dl.status_code == 200
        assert "application/zip" in dl.headers["content-type"]
        assert 'filename="gemini-hub-extension.zip"' in dl.headers.get("content-disposition", "")
        assert dl.headers.get("x-content-type-options") == "nosniff"
        assert dl.content == expected_zip

        files_res = client.get("/api/admin/extension/files")
        assert files_res.status_code == 200
        assert files_res.json()["files"] == sorted(ALLOWED_EXTENSION_FILES)

    # 2. Missing extension directory cleanly returns 404
    settings2 = HubSettings(
        data_dir=tmp_path / "data2",
        master_key="test-master-key-for-extension-missing",
        admin_password="AdminPassword#123",
    )
    app_missing = create_hub_app(
        settings=settings2,
        extension_dir=tmp_path / "missing_ext",
    )
    with TestClient(app_missing, raise_server_exceptions=False) as client2:
        assert client2.post("/api/auth/login", json={"password": "AdminPassword#123"}).status_code == 200
        assert client2.get("/api/admin/extension/download").status_code == 404


def test_source_packager_includes_extension_when_present_and_isolates_secrets(tmp_path: Path):
    source_pkg = _load_module("package_source_ext", PACKAGE_SOURCE_SCRIPT)
    src_root = tmp_path / "repo"
    for dir_name in ("app", "hub", "web", "extension", "scripts"):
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

    # Plant forbidden artifacts inside extension/
    (src_root / "extension" / ".env.local").write_text("SECRET=1\n", encoding="utf-8")
    (src_root / "extension" / "leaked.key").write_text("KEY\n", encoding="utf-8")
    (src_root / "extension" / "out.zip").write_bytes(b"PK\x03\x04")
    secret_file = tmp_path / "secret_blob"
    secret_file.write_bytes(b"HARDLINK_SECRET_IN_EXT")
    os.link(secret_file, src_root / "extension" / "hardlinked.txt")
    os.symlink("/etc/passwd", src_root / "extension" / "passwd-link")

    out_tar = tmp_path / "source.tar.gz"
    archived = source_pkg.build_source_archive(src_root, out_tar, require_extension=True)
    assert "extension/manifest.json" in archived
    assert "extension/popup.js" in archived
    assert "scripts/package-extension.py" in archived

    with tarfile.open(out_tar, mode="r:gz") as tf:
        names = {m.name for m in tf.getmembers()}
        for forbidden in (
            "extension/.env.local",
            "extension/leaked.key",
            "extension/out.zip",
            "extension/hardlinked.txt",
            "extension/passwd-link",
        ):
            assert forbidden not in names

    dockerfile = (REPO_ROOT / "Dockerfile").read_text(encoding="utf-8")
    assert "COPY extension/ /src/extension/" in dockerfile
    assert "COPY extension/ extension/" in dockerfile
    assert "scripts/package-extension.py" in dockerfile
