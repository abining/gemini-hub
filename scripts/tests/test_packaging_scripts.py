"""Regression tests for Gemini Hub packaging and lifecycle scripts (PKG-01, PKG-02, PKG-03)."""

from __future__ import annotations

import gzip
import hashlib
import http.server
import io
import json
import os
import shutil
import sqlite3
import subprocess
import tarfile
import tempfile
import threading
import unittest
from pathlib import Path

from hub.config import HubSettings
from hub.crypto import MasterKeyManager
from hub.db import HubDatabase

REPO_ROOT = Path(__file__).resolve().parents[2]
SCRIPTS_DIR = REPO_ROOT / "scripts"


def _sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _write_sha256_manifest(directory: Path, filenames: list[str], out_name: str = "SHA256SUMS") -> Path:
    lines = [f"{_sha256_file(directory / name)}  {name}" for name in filenames]
    out = directory / out_name
    out.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return out


def _make_classic_archive(
    artifact_dir: Path,
    image_ref: str,
    *,
    override_image_id: str | None = None,
    commit: str = "a" * 40,
) -> tuple[str, str]:
    """Create a minimal valid Classic Docker save archive without index.json."""
    layer_buf = io.BytesIO()
    with tarfile.open(fileobj=layer_buf, mode="w") as ltf:
        data = b"classic-layer\n"
        ti = tarfile.TarInfo("app.txt")
        ti.size = len(data)
        ltf.addfile(ti, io.BytesIO(data))
    layer_tar = layer_buf.getvalue()
    diff_id = "sha256:" + hashlib.sha256(layer_tar).hexdigest()

    cfg_bytes = json.dumps(
        {
            "os": "linux",
            "architecture": "amd64",
            "rootfs": {"type": "layers", "diff_ids": [diff_id]},
        }
    ).encode("utf-8")
    cfg_hex = hashlib.sha256(cfg_bytes).hexdigest()
    cfg_digest = f"sha256:{cfg_hex}"

    manifest_bytes = json.dumps(
        [
            {
                "Config": f"{cfg_hex}.json",
                "RepoTags": [image_ref],
                "Layers": ["layer0/layer.tar"],
            }
        ]
    ).encode("utf-8")

    archive_path = artifact_dir / "gemini-hub-linux-amd64.tar.gz"
    with tarfile.open(archive_path, "w:gz") as atf:
        for rel, content in (
            ("manifest.json", manifest_bytes),
            (f"{cfg_hex}.json", cfg_bytes),
            ("layer0/layer.tar", layer_tar),
        ):
            ti = tarfile.TarInfo(rel)
            ti.size = len(content)
            atf.addfile(ti, io.BytesIO(content))

    recorded_id = override_image_id or cfg_digest
    (artifact_dir / "image-ref.txt").write_text(image_ref + "\n", encoding="utf-8")
    (artifact_dir / "image-id.txt").write_text(recorded_id + "\n", encoding="utf-8")
    (artifact_dir / "source-commit.txt").write_text(commit + "\n", encoding="utf-8")
    _write_sha256_manifest(
        artifact_dir,
        ["gemini-hub-linux-amd64.tar.gz", "image-ref.txt", "image-id.txt", "source-commit.txt"],
    )
    return recorded_id, cfg_digest


def _make_oci_archive(
    artifact_dir: Path,
    image_ref: str,
    *,
    override_image_id: str | None = None,
    commit: str = "b" * 40,
) -> tuple[str, str]:
    """Create a minimal valid nested OCI index + Docker compat archive."""
    layer_buf = io.BytesIO()
    with tarfile.open(fileobj=layer_buf, mode="w") as ltf:
        data = b"oci-layer\n"
        ti = tarfile.TarInfo("app.txt")
        ti.size = len(data)
        ltf.addfile(ti, io.BytesIO(data))
    layer_tar = layer_buf.getvalue()
    diff_id = "sha256:" + hashlib.sha256(layer_tar).hexdigest()
    layer_gz = gzip.compress(layer_tar)
    layer_digest = "sha256:" + hashlib.sha256(layer_gz).hexdigest()

    cfg_bytes = json.dumps(
        {
            "os": "linux",
            "architecture": "amd64",
            "rootfs": {"type": "layers", "diff_ids": [diff_id]},
        }
    ).encode("utf-8")
    cfg_digest = "sha256:" + hashlib.sha256(cfg_bytes).hexdigest()

    plat_manifest = json.dumps(
        {
            "schemaVersion": 2,
            "config": {
                "mediaType": "application/vnd.oci.image.config.v1+json",
                "digest": cfg_digest,
                "size": len(cfg_bytes),
            },
            "layers": [
                {
                    "mediaType": "application/vnd.oci.image.layer.v1.tar+gzip",
                    "digest": layer_digest,
                    "size": len(layer_gz),
                }
            ],
        }
    ).encode("utf-8")
    plat_digest = "sha256:" + hashlib.sha256(plat_manifest).hexdigest()

    nested_index = json.dumps(
        {
            "schemaVersion": 2,
            "manifests": [
                {
                    "mediaType": "application/vnd.oci.image.manifest.v1+json",
                    "digest": plat_digest,
                    "size": len(plat_manifest),
                    "platform": {"os": "linux", "architecture": "amd64"},
                }
            ],
        }
    ).encode("utf-8")
    nested_digest = "sha256:" + hashlib.sha256(nested_index).hexdigest()

    top_index = json.dumps(
        {
            "schemaVersion": 2,
            "manifests": [
                {
                    "mediaType": "application/vnd.oci.image.index.v1+json",
                    "digest": nested_digest,
                    "size": len(nested_index),
                }
            ],
        }
    ).encode("utf-8")
    docker_manifest = json.dumps(
        [
            {
                "Config": f"blobs/sha256/{cfg_digest.split(':')[1]}",
                "RepoTags": [image_ref],
                "Layers": [f"blobs/sha256/{layer_digest.split(':')[1]}"],
            }
        ]
    ).encode("utf-8")

    archive_path = artifact_dir / "gemini-hub-linux-amd64.tar.gz"
    with tarfile.open(archive_path, "w:gz") as atf:
        for rel, content in (
            ("index.json", top_index),
            ("manifest.json", docker_manifest),
            (f"blobs/sha256/{nested_digest.split(':')[1]}", nested_index),
            (f"blobs/sha256/{plat_digest.split(':')[1]}", plat_manifest),
            (f"blobs/sha256/{cfg_digest.split(':')[1]}", cfg_bytes),
            (f"blobs/sha256/{layer_digest.split(':')[1]}", layer_gz),
        ):
            ti = tarfile.TarInfo(rel)
            ti.size = len(content)
            atf.addfile(ti, io.BytesIO(content))

    recorded_id = override_image_id or nested_digest
    (artifact_dir / "image-ref.txt").write_text(image_ref + "\n", encoding="utf-8")
    (artifact_dir / "image-id.txt").write_text(recorded_id + "\n", encoding="utf-8")
    (artifact_dir / "source-commit.txt").write_text(commit + "\n", encoding="utf-8")
    _write_sha256_manifest(
        artifact_dir,
        ["gemini-hub-linux-amd64.tar.gz", "image-ref.txt", "image-id.txt", "source-commit.txt"],
    )
    return recorded_id, cfg_digest


def _make_config_bound_oci_archive(
    artifact_dir: Path,
    image_ref: str,
    *,
    override_image_id: str | None = None,
    override_tag_annotation: str | None = None,
    override_arch: str = "amd64",
    tamper_oci_layer_size: bool = False,
    tamper_diff_id: bool = False,
    commit: str = "d" * 40,
) -> tuple[str, str, str]:
    """Create an OCI layout archive whose image-id.txt is config_digest (matching docker save)."""
    layer_buf = io.BytesIO()
    with tarfile.open(fileobj=layer_buf, mode="w") as ltf:
        data = b"config-bound-oci-layer\n"
        ti = tarfile.TarInfo("app.txt")
        ti.size = len(data)
        ltf.addfile(ti, io.BytesIO(data))
    layer_tar = layer_buf.getvalue()
    layer_digest = "sha256:" + hashlib.sha256(layer_tar).hexdigest()
    diff_id = "sha256:" + ("f" * 64 if tamper_diff_id else layer_digest.split(":", 1)[1])

    cfg_bytes = json.dumps(
        {
            "os": "linux",
            "architecture": override_arch,
            "rootfs": {"type": "layers", "diff_ids": [diff_id]},
        }
    ).encode("utf-8")
    cfg_digest = "sha256:" + hashlib.sha256(cfg_bytes).hexdigest()

    reported_layer_size = len(layer_tar) + (123 if tamper_oci_layer_size else 0)
    oci_manifest = json.dumps(
        {
            "schemaVersion": 2,
            "mediaType": "application/vnd.oci.image.manifest.v1+json",
            "config": {
                "mediaType": "application/vnd.oci.image.config.v1+json",
                "digest": cfg_digest,
                "size": len(cfg_bytes),
            },
            "layers": [
                {
                    "mediaType": "application/vnd.oci.image.layer.v1.tar",
                    "digest": layer_digest,
                    "size": reported_layer_size,
                }
            ],
        }
    ).encode("utf-8")
    oci_manifest_digest = "sha256:" + hashlib.sha256(oci_manifest).hexdigest()

    tag_part = image_ref.rsplit(":", 1)[-1]
    ann_tag = override_tag_annotation if override_tag_annotation is not None else tag_part
    top_index = json.dumps(
        {
            "schemaVersion": 2,
            "mediaType": "application/vnd.oci.image.index.v1+json",
            "manifests": [
                {
                    "mediaType": "application/vnd.oci.image.manifest.v1+json",
                    "digest": oci_manifest_digest,
                    "size": len(oci_manifest),
                    "annotations": {
                        "io.containerd.image.name": f"docker.io/library/{image_ref}",
                        "org.opencontainers.image.ref.name": ann_tag,
                    },
                }
            ],
        }
    ).encode("utf-8")

    docker_manifest = json.dumps(
        [
            {
                "Config": f"blobs/sha256/{cfg_digest.split(':')[1]}",
                "RepoTags": [image_ref],
                "Layers": [f"blobs/sha256/{layer_digest.split(':')[1]}"],
                "LayerSources": {
                    layer_digest: {
                        "mediaType": "application/vnd.oci.image.layer.v1.tar",
                        "size": len(layer_tar),
                        "digest": layer_digest,
                    }
                },
            }
        ]
    ).encode("utf-8")
    oci_layout = json.dumps({"imageLayoutVersion": "1.0.0"}).encode("utf-8")

    archive_path = artifact_dir / "gemini-hub-linux-amd64.tar.gz"
    with tarfile.open(archive_path, "w:gz") as atf:
        for rel, content in (
            ("oci-layout", oci_layout),
            ("index.json", top_index),
            ("manifest.json", docker_manifest),
            (f"blobs/sha256/{oci_manifest_digest.split(':')[1]}", oci_manifest),
            (f"blobs/sha256/{cfg_digest.split(':')[1]}", cfg_bytes),
            (f"blobs/sha256/{layer_digest.split(':')[1]}", layer_tar),
        ):
            ti = tarfile.TarInfo(rel)
            ti.size = len(content)
            atf.addfile(ti, io.BytesIO(content))

    recorded_id = override_image_id or cfg_digest
    (artifact_dir / "image-ref.txt").write_text(image_ref + "\n", encoding="utf-8")
    (artifact_dir / "image-id.txt").write_text(recorded_id + "\n", encoding="utf-8")
    (artifact_dir / "source-commit.txt").write_text(commit + "\n", encoding="utf-8")
    _write_sha256_manifest(
        artifact_dir,
        ["gemini-hub-linux-amd64.tar.gz", "image-ref.txt", "image-id.txt", "source-commit.txt"],
    )
    return recorded_id, cfg_digest, oci_manifest_digest


def _make_custom_gzip_oci_archive(
    artifact_dir: Path,
    image_ref: str,
    *,
    layer_blob: bytes,
    expected_diff_id: str,
    commit: str = "f" * 40,
) -> tuple[str, str]:
    """Create a full OCI archive with an arbitrary gzip layer blob and matching descriptors."""
    layer_digest = "sha256:" + hashlib.sha256(layer_blob).hexdigest()

    cfg_bytes = json.dumps(
        {
            "os": "linux",
            "architecture": "amd64",
            "rootfs": {"type": "layers", "diff_ids": [expected_diff_id]},
        }
    ).encode("utf-8")
    cfg_digest = "sha256:" + hashlib.sha256(cfg_bytes).hexdigest()

    oci_manifest = json.dumps(
        {
            "schemaVersion": 2,
            "mediaType": "application/vnd.oci.image.manifest.v1+json",
            "config": {
                "mediaType": "application/vnd.oci.image.config.v1+json",
                "digest": cfg_digest,
                "size": len(cfg_bytes),
            },
            "layers": [
                {
                    "mediaType": "application/vnd.oci.image.layer.v1.tar+gzip",
                    "digest": layer_digest,
                    "size": len(layer_blob),
                }
            ],
        }
    ).encode("utf-8")
    oci_manifest_digest = "sha256:" + hashlib.sha256(oci_manifest).hexdigest()

    nested_index = json.dumps(
        {
            "schemaVersion": 2,
            "manifests": [
                {
                    "mediaType": "application/vnd.oci.image.manifest.v1+json",
                    "digest": oci_manifest_digest,
                    "size": len(oci_manifest),
                    "platform": {"os": "linux", "architecture": "amd64"},
                }
            ],
        }
    ).encode("utf-8")
    nested_digest = "sha256:" + hashlib.sha256(nested_index).hexdigest()

    top_index = json.dumps(
        {
            "schemaVersion": 2,
            "manifests": [
                {
                    "mediaType": "application/vnd.oci.image.index.v1+json",
                    "digest": nested_digest,
                    "size": len(nested_index),
                }
            ],
        }
    ).encode("utf-8")

    docker_manifest = json.dumps(
        [
            {
                "Config": f"blobs/sha256/{cfg_digest.split(':')[1]}",
                "RepoTags": [image_ref],
                "Layers": [f"blobs/sha256/{layer_digest.split(':')[1]}"],
            }
        ]
    ).encode("utf-8")

    archive_path = artifact_dir / "gemini-hub-linux-amd64.tar.gz"
    with tarfile.open(archive_path, "w:gz") as atf:
        for rel, content in (
            ("index.json", top_index),
            ("manifest.json", docker_manifest),
            (f"blobs/sha256/{nested_digest.split(':')[1]}", nested_index),
            (f"blobs/sha256/{oci_manifest_digest.split(':')[1]}", oci_manifest),
            (f"blobs/sha256/{cfg_digest.split(':')[1]}", cfg_bytes),
            (f"blobs/sha256/{layer_digest.split(':')[1]}", layer_blob),
        ):
            ti = tarfile.TarInfo(rel)
            ti.size = len(content)
            atf.addfile(ti, io.BytesIO(content))

    (artifact_dir / "image-ref.txt").write_text(image_ref + "\n", encoding="utf-8")
    (artifact_dir / "image-id.txt").write_text(nested_digest + "\n", encoding="utf-8")
    (artifact_dir / "source-commit.txt").write_text(commit + "\n", encoding="utf-8")
    _write_sha256_manifest(
        artifact_dir,
        ["gemini-hub-linux-amd64.tar.gz", "image-ref.txt", "image-id.txt", "source-commit.txt"],
    )
    return nested_digest, cfg_digest


def _make_multi_descriptor_oci_archive(
    artifact_dir: Path,
    image_ref: str,
    *,
    bind_to: str = "config",
    commit: str = "e" * 40,
) -> dict[str, str]:
    """Create an OCI index archive with amd64, arm64, and attestation descriptors."""
    layer_buf = io.BytesIO()
    with tarfile.open(fileobj=layer_buf, mode="w") as ltf:
        data = b"multi-descriptor-oci-layer\n"
        ti = tarfile.TarInfo("app.txt")
        ti.size = len(data)
        ltf.addfile(ti, io.BytesIO(data))
    layer_tar = layer_buf.getvalue()
    diff_id = "sha256:" + hashlib.sha256(layer_tar).hexdigest()
    layer_gz = gzip.compress(layer_tar)
    layer_digest = "sha256:" + hashlib.sha256(layer_gz).hexdigest()

    cfg_bytes = json.dumps(
        {
            "os": "linux",
            "architecture": "amd64",
            "rootfs": {"type": "layers", "diff_ids": [diff_id]},
        }
    ).encode("utf-8")
    cfg_digest = "sha256:" + hashlib.sha256(cfg_bytes).hexdigest()

    amd64_manifest = json.dumps(
        {
            "schemaVersion": 2,
            "mediaType": "application/vnd.oci.image.manifest.v1+json",
            "config": {
                "mediaType": "application/vnd.oci.image.config.v1+json",
                "digest": cfg_digest,
                "size": len(cfg_bytes),
            },
            "layers": [
                {
                    "mediaType": "application/vnd.oci.image.layer.v1.tar+gzip",
                    "digest": layer_digest,
                    "size": len(layer_gz),
                }
            ],
        }
    ).encode("utf-8")
    amd64_manifest_digest = "sha256:" + hashlib.sha256(amd64_manifest).hexdigest()

    arm64_cfg = json.dumps(
        {
            "os": "linux",
            "architecture": "arm64",
            "rootfs": {"type": "layers", "diff_ids": [diff_id]},
        }
    ).encode("utf-8")
    arm64_cfg_digest = "sha256:" + hashlib.sha256(arm64_cfg).hexdigest()
    arm64_manifest = json.dumps(
        {
            "schemaVersion": 2,
            "mediaType": "application/vnd.oci.image.manifest.v1+json",
            "config": {
                "mediaType": "application/vnd.oci.image.config.v1+json",
                "digest": arm64_cfg_digest,
                "size": len(arm64_cfg),
            },
            "layers": [
                {
                    "mediaType": "application/vnd.oci.image.layer.v1.tar+gzip",
                    "digest": layer_digest,
                    "size": len(layer_gz),
                }
            ],
        }
    ).encode("utf-8")
    arm64_manifest_digest = "sha256:" + hashlib.sha256(arm64_manifest).hexdigest()

    att_blob = json.dumps({"schemaVersion": 2, "mediaType": "application/vnd.oci.image.manifest.v1+json"}).encode(
        "utf-8"
    )
    att_digest = "sha256:" + hashlib.sha256(att_blob).hexdigest()

    parent_index = json.dumps(
        {
            "schemaVersion": 2,
            "mediaType": "application/vnd.oci.image.index.v1+json",
            "manifests": [
                {
                    "mediaType": "application/vnd.oci.image.manifest.v1+json",
                    "digest": amd64_manifest_digest,
                    "size": len(amd64_manifest),
                    "platform": {"os": "linux", "architecture": "amd64"},
                },
                {
                    "mediaType": "application/vnd.oci.image.manifest.v1+json",
                    "digest": arm64_manifest_digest,
                    "size": len(arm64_manifest),
                    "platform": {"os": "linux", "architecture": "arm64"},
                },
                {
                    "mediaType": "application/vnd.oci.image.manifest.v1+json",
                    "digest": att_digest,
                    "size": len(att_blob),
                    "annotations": {"vnd.docker.reference.type": "attestation-manifest"},
                    "platform": {"os": "unknown", "architecture": "unknown"},
                },
            ],
        }
    ).encode("utf-8")
    parent_index_digest = "sha256:" + hashlib.sha256(parent_index).hexdigest()

    tag_part = image_ref.rsplit(":", 1)[-1]
    top_index = json.dumps(
        {
            "schemaVersion": 2,
            "manifests": [
                {
                    "mediaType": "application/vnd.oci.image.index.v1+json",
                    "digest": parent_index_digest,
                    "size": len(parent_index),
                    "annotations": {"org.opencontainers.image.ref.name": tag_part},
                },
                {
                    "mediaType": "application/vnd.oci.image.manifest.v1+json",
                    "digest": att_digest,
                    "size": len(att_blob),
                    "annotations": {"vnd.docker.reference.type": "attestation-manifest"},
                },
            ],
        }
    ).encode("utf-8")

    docker_manifest = json.dumps(
        [
            {
                "Config": f"blobs/sha256/{cfg_digest.split(':')[1]}",
                "RepoTags": [image_ref],
                "Layers": [f"blobs/sha256/{layer_digest.split(':')[1]}"],
            }
        ]
    ).encode("utf-8")

    archive_path = artifact_dir / "gemini-hub-linux-amd64.tar.gz"
    with tarfile.open(archive_path, "w:gz") as atf:
        for rel, content in (
            ("oci-layout", json.dumps({"imageLayoutVersion": "1.0.0"}).encode("utf-8")),
            ("index.json", top_index),
            ("manifest.json", docker_manifest),
            (f"blobs/sha256/{parent_index_digest.split(':')[1]}", parent_index),
            (f"blobs/sha256/{amd64_manifest_digest.split(':')[1]}", amd64_manifest),
            (f"blobs/sha256/{arm64_manifest_digest.split(':')[1]}", arm64_manifest),
            (f"blobs/sha256/{att_digest.split(':')[1]}", att_blob),
            (f"blobs/sha256/{cfg_digest.split(':')[1]}", cfg_bytes),
            (f"blobs/sha256/{arm64_cfg_digest.split(':')[1]}", arm64_cfg),
            (f"blobs/sha256/{layer_digest.split(':')[1]}", layer_gz),
        ):
            ti = tarfile.TarInfo(rel)
            ti.size = len(content)
            atf.addfile(ti, io.BytesIO(content))

    recorded_id = cfg_digest if bind_to == "config" else parent_index_digest
    (artifact_dir / "image-ref.txt").write_text(image_ref + "\n", encoding="utf-8")
    (artifact_dir / "image-id.txt").write_text(recorded_id + "\n", encoding="utf-8")
    (artifact_dir / "source-commit.txt").write_text(commit + "\n", encoding="utf-8")
    _write_sha256_manifest(
        artifact_dir,
        ["gemini-hub-linux-amd64.tar.gz", "image-ref.txt", "image-id.txt", "source-commit.txt"],
    )
    return {
        "ci_id": recorded_id,
        "config": cfg_digest,
        "manifest": amd64_manifest_digest,
        "index": parent_index_digest,
        "arm64_manifest": arm64_manifest_digest,
        "attestation": att_digest,
    }


def _create_synthetic_hub_deploy(deploy_dir: Path, app_image: str) -> tuple[MasterKeyManager, str]:
    """Initialize deploy_dir with synthetic master.key, .env, compose.yaml, and hub.db."""
    shutil.copy2(REPO_ROOT / "compose.yaml", deploy_dir / "compose.yaml")
    shutil.copy2(REPO_ROOT / ".env.example", deploy_dir / ".env.example")
    subprocess.run(
        [str(SCRIPTS_DIR / "init-prod.sh"), "--dir", str(deploy_dir), "--skip-admin"],
        check=True,
        capture_output=True,
        text=True,
    )
    env_file = deploy_dir / ".env"
    env_text = env_file.read_text(encoding="utf-8").replace(
        "APP_IMAGE=ghcr.io/your-org/gemini-hub:<commit-sha>-gemini-hub",
        f"APP_IMAGE={app_image}",
    )
    env_file.write_text(env_text, encoding="utf-8")

    cfg = HubSettings(
        env="production",
        require_master_key=True,
        data_dir=deploy_dir / "data",
        master_key_file=deploy_dir / "secrets" / "master.key",
    )
    cfg.prepare_directories()
    mkm = MasterKeyManager.from_settings(cfg)
    db = HubDatabase(cfg.resolved_db_path)
    db.create_account(
        account_id="acc-synthetic",
        label="Synthetic Account",
        cookie_header="__Secure-1PSID=synthetic_psid_token_999; __Secure-1PSIDTS=synthetic_ts",
        psid="synthetic_psid_token_999",
        has_psidts=True,
        fingerprint="1234abcd5678ef00",
        crypto=mkm,
    )
    db.close()
    return mkm, "synthetic_psid_token_999"


def _write_mock_docker(bin_dir: Path, state_dir: Path) -> Path:
    """Create a stateful mock docker CLI recording every call and simulating compose/image state."""
    bin_dir.mkdir(parents=True, exist_ok=True)
    mock_path = bin_dir / "docker"
    mock_path.write_text(
        f"""#!/usr/bin/env python3
import json
import os
import sys
from pathlib import Path

state_dir = Path({str(state_dir)!r})
log_file = state_dir / "docker-calls.jsonl"
images_file = state_dir / "images.json"
running_file = state_dir / "running.txt"
fail_on_file = state_dir / "fail-up-on-image.txt"

args = sys.argv[1:]
cwd = Path.cwd()
env_file = cwd / ".env"
current_env_image = ""
if env_file.is_file():
    for ln in env_file.read_text(encoding="utf-8").splitlines():
        if ln.startswith("APP_IMAGE="):
            current_env_image = ln.split("=", 1)[1].strip()
            break

with open(log_file, "a", encoding="utf-8") as fh:
    fh.write(json.dumps({{"args": args, "app_image": current_env_image}}) + "\\n")

images = json.loads(images_file.read_text(encoding="utf-8")) if images_file.is_file() else {{}}

if args[:2] == ["compose", "ps"]:
    is_running = running_file.read_text(encoding="utf-8").strip() == "true" if running_file.is_file() else False
    if is_running:
        print("synthetic-cid")
    sys.exit(0)

if args[:2] == ["compose", "stop"]:
    running_file.write_text("false", encoding="utf-8")
    sys.exit(0)

if args[:2] == ["compose", "up"]:
    if fail_on_file.is_file():
        bad_vals = {{ln.strip() for ln in fail_on_file.read_text(encoding="utf-8").splitlines() if ln.strip()}}
        if current_env_image in bad_vals:
            print(f"MOCK ERROR: refusing to start bad image {{current_env_image}}", file=sys.stderr)
            sys.exit(37)
    running_file.write_text("true", encoding="utf-8")
    sys.exit(0)

if args[:2] == ["compose", "logs"]:
    print("mock container logs")
    sys.exit(0)

if args[:1] == ["load"]:
    if (state_dir / "load-image-ref.txt").is_file() and (state_dir / "load-image-id.txt").is_file():
        ref = (state_dir / "load-image-ref.txt").read_text(encoding="utf-8").strip()
        img_id = (state_dir / "load-image-id.txt").read_text(encoding="utf-8").strip()
        images[ref] = {{"Id": img_id, "Arch": "linux/amd64"}}
        images_file.write_text(json.dumps(images), encoding="utf-8")
    sys.exit(0)

if args[:2] == ["image", "inspect"]:
    ref = args[2]
    if ref not in images:
        sys.exit(1)
    fmt = args[args.index("--format") + 1] if "--format" in args else ""
    if "Architecture" in fmt:
        print(images[ref].get("Arch", "linux/amd64"))
    elif ".Id" in fmt:
        print(images[ref]["Id"])
    sys.exit(0)

if args[:1] == ["inspect"]:
    fmt = ""
    if "--format" in args:
        fmt = args[args.index("--format") + 1]
    elif "-f" in args:
        fmt = args[args.index("-f") + 1]
    is_running = running_file.read_text(encoding="utf-8").strip() == "true" if running_file.is_file() else False
    if "State.Running" in fmt and "State.Restarting" in fmt:
        print("true:false" if is_running else "false:false")
    elif "State.Running" in fmt:
        print("true" if is_running else "false")
    elif "State.Health" in fmt:
        print("healthy" if is_running else "exited")
    sys.exit(0)

sys.exit(0)
""",
        encoding="utf-8",
    )
    os.chmod(mock_path, 0o755)
    return mock_path


class _HealthHandler(http.server.BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        if self.path == "/health":
            payload = b'{"status":"ok","ready":false,"db":"ok"}'
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)
            return
        self.send_response(404)
        self.end_headers()

    def log_message(self, format: str, *args: object) -> None:
        return


class _HealthServer:
    def __init__(self) -> None:
        self._server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _HealthHandler)
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)

    @property
    def url(self) -> str:
        port = self._server.server_address[1]
        return f"http://127.0.0.1:{port}/health"

    def __enter__(self) -> _HealthServer:
        self._thread.start()
        return self

    def __exit__(self, *args: object) -> None:
        self._server.shutdown()
        self._server.server_close()


class PackagingScriptsRegressionTests(unittest.TestCase):
    # --- PKG-01 ---

    def test_pkg01_classic_docker_mismatch_rejected_without_runtime_override(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            art = Path(tmp) / "art"
            art.mkdir()
            ref = "ghcr.io/example/gemini-hub:1111111111111111111111111111111111111111-gemini-hub"
            _make_classic_archive(art, ref, override_image_id="sha256:" + "0" * 64)

            r = subprocess.run(
                ["python3", str(SCRIPTS_DIR / "verify-oci-archive.py"), str(art), "--write-runtime-id"],
                capture_output=True,
                text=True,
            )
            self.assertNotEqual(r.returncode, 0, r.stdout)
            self.assertIn("does not match image-id.txt", r.stderr)
            self.assertFalse((art / "runtime-image-id.txt").exists())
            self.assertFalse((art / "SHA256SUMS.runtime").exists())

    def test_pkg01_classic_docker_match_succeeds_without_unneeded_override(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            art = Path(tmp) / "art"
            art.mkdir()
            ref = "ghcr.io/example/gemini-hub:2222222222222222222222222222222222222222-gemini-hub"
            _make_classic_archive(art, ref)

            r = subprocess.run(
                ["python3", str(SCRIPTS_DIR / "verify-oci-archive.py"), str(art), "--write-runtime-id"],
                capture_output=True,
                text=True,
            )
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertFalse((art / "runtime-image-id.txt").exists())

    def test_pkg01_classic_archive_with_forged_runtime_override_blocked_by_upgrade(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            deploy = root / "deploy"
            art = root / "art"
            mock_bin = root / "bin"
            mock_state = root / "state"
            deploy.mkdir()
            art.mkdir()
            mock_state.mkdir()
            _write_mock_docker(mock_bin, mock_state)

            prev_ref = "ghcr.io/example/gemini-hub:aaaaaaa-gemini-hub"
            _create_synthetic_hub_deploy(deploy, prev_ref)

            new_ref = "ghcr.io/example/gemini-hub:bbbbbbb-gemini-hub"
            _, cfg_digest = _make_classic_archive(art, new_ref, override_image_id="sha256:" + "0" * 64)
            # Attacker places runtime-image-id.txt matching Classic config digest + valid SHA256SUMS.runtime
            (art / "runtime-image-id.txt").write_text(cfg_digest + "\n", encoding="utf-8")
            _write_sha256_manifest(art, ["runtime-image-id.txt"], out_name="SHA256SUMS.runtime")

            env = os.environ.copy()
            env["PATH"] = f"{mock_bin}:{env['PATH']}"
            r = subprocess.run(
                [str(SCRIPTS_DIR / "upgrade.sh"), "--dir", str(deploy), "--artifact-dir", str(art)],
                env=env,
                capture_output=True,
                text=True,
            )
            self.assertNotEqual(r.returncode, 0)
            self.assertIn("Classic Docker archive rejected", r.stderr)
            self.assertFalse((mock_state / "docker-calls.jsonl").exists(), "Must fail before calling docker")

    def test_pkg01_oci_chain_allows_runtime_mapping_and_blocks_tampering(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            deploy = root / "deploy"
            art = root / "art"
            mock_bin = root / "bin"
            mock_state = root / "state"
            deploy.mkdir()
            art.mkdir()
            mock_state.mkdir()
            _write_mock_docker(mock_bin, mock_state)

            prev_ref = "ghcr.io/example/gemini-hub:aaaaaaa-gemini-hub"
            _create_synthetic_hub_deploy(deploy, prev_ref)

            new_ref = "ghcr.io/example/gemini-hub:ccccccc-gemini-hub"
            ci_id, cfg_digest = _make_oci_archive(art, new_ref)

            # 1. Legitimate OCI mapping works
            r = subprocess.run(
                ["python3", str(SCRIPTS_DIR / "verify-oci-archive.py"), str(art), "--write-runtime-id"],
                capture_output=True,
                text=True,
            )
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertEqual((art / "runtime-image-id.txt").read_text(encoding="utf-8").strip(), cfg_digest)
            self.assertEqual((art / "image-id.txt").read_text(encoding="utf-8").strip(), ci_id)

            # 2. Tamper runtime-image-id.txt (even with valid SHA256SUMS.runtime) -> upgrade must reject
            (art / "runtime-image-id.txt").write_text("sha256:" + "9" * 64 + "\n", encoding="utf-8")
            _write_sha256_manifest(art, ["runtime-image-id.txt"], out_name="SHA256SUMS.runtime")

            env = os.environ.copy()
            env["PATH"] = f"{mock_bin}:{env['PATH']}"
            r_tamper = subprocess.run(
                [str(SCRIPTS_DIR / "upgrade.sh"), "--dir", str(deploy), "--artifact-dir", str(art)],
                env=env,
                capture_output=True,
                text=True,
            )
            self.assertNotEqual(r_tamper.returncode, 0)
            self.assertIn("does not match verified archive config digest", r_tamper.stderr)
            self.assertFalse((mock_state / "docker-calls.jsonl").exists())

            # 3. Restore valid runtime-image-id.txt and run end-to-end mock upgrade
            (art / "runtime-image-id.txt").write_text(cfg_digest + "\n", encoding="utf-8")
            _write_sha256_manifest(art, ["runtime-image-id.txt"], out_name="SHA256SUMS.runtime")
            (mock_state / "load-image-ref.txt").write_text(new_ref + "\n", encoding="utf-8")
            (mock_state / "load-image-id.txt").write_text(cfg_digest + "\n", encoding="utf-8")

            with _HealthServer() as srv:
                env["HUB_HEALTH_URL"] = srv.url
                r_ok = subprocess.run(
                    [str(SCRIPTS_DIR / "upgrade.sh"), "--dir", str(deploy), "--artifact-dir", str(art)],
                    env=env,
                    capture_output=True,
                    text=True,
                )
            self.assertEqual(r_ok.returncode, 0, r_ok.stderr)
            self.assertIn(f"APP_IMAGE={new_ref}", (deploy / ".env").read_text(encoding="utf-8"))

    def test_pkg01_config_bound_oci_archive_positive_and_upgrade_succeeds(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            deploy = root / "deploy"
            art = root / "art"
            mock_bin = root / "bin"
            mock_state = root / "state"
            deploy.mkdir()
            art.mkdir()
            mock_state.mkdir()
            _write_mock_docker(mock_bin, mock_state)

            prev_ref = "gemini-hub:aaaaaaa-gemini-hub"
            _create_synthetic_hub_deploy(deploy, prev_ref)

            new_ref = "gemini-hub:dddddddddddddddddddddddddddddddddddddddd-gemini-hub"
            recorded_id, cfg_digest, manifest_digest = _make_config_bound_oci_archive(art, new_ref)
            self.assertEqual(recorded_id, cfg_digest)
            self.assertNotEqual(manifest_digest, cfg_digest)

            r = subprocess.run(
                ["python3", str(SCRIPTS_DIR / "verify-oci-archive.py"), str(art), "--write-runtime-id"],
                capture_output=True,
                text=True,
            )
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertIn("Archive format  : OCI", r.stdout)
            self.assertFalse((art / "runtime-image-id.txt").exists())

            (mock_state / "load-image-ref.txt").write_text(new_ref + "\n", encoding="utf-8")
            (mock_state / "load-image-id.txt").write_text(cfg_digest + "\n", encoding="utf-8")

            env = os.environ.copy()
            env["PATH"] = f"{mock_bin}:{env['PATH']}"
            with _HealthServer() as srv:
                env["HUB_HEALTH_URL"] = srv.url
                r_up = subprocess.run(
                    [str(SCRIPTS_DIR / "upgrade.sh"), "--dir", str(deploy), "--artifact-dir", str(art)],
                    env=env,
                    capture_output=True,
                    text=True,
                )
            self.assertEqual(r_up.returncode, 0, r_up.stderr)
            self.assertIn(f"APP_IMAGE={new_ref}", (deploy / ".env").read_text(encoding="utf-8"))

    def test_pkg01_config_bound_oci_archive_negative_cases_rejected(self) -> None:
        new_ref = "gemini-hub:eeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeee-gemini-hub"
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)

            # 1. Wrong image-id.txt
            art_bad_id = root / "bad_id"
            art_bad_id.mkdir()
            _make_config_bound_oci_archive(art_bad_id, new_ref, override_image_id="sha256:" + "0" * 64)
            r1 = subprocess.run(
                ["python3", str(SCRIPTS_DIR / "verify-oci-archive.py"), str(art_bad_id)],
                capture_output=True,
                text=True,
            )
            self.assertNotEqual(r1.returncode, 0)

            # 2. Tampered OCI layer size
            art_bad_size = root / "bad_size"
            art_bad_size.mkdir()
            _make_config_bound_oci_archive(art_bad_size, new_ref, tamper_oci_layer_size=True)
            r2 = subprocess.run(
                ["python3", str(SCRIPTS_DIR / "verify-oci-archive.py"), str(art_bad_size)],
                capture_output=True,
                text=True,
            )
            self.assertNotEqual(r2.returncode, 0)
            self.assertIn("size mismatch", r2.stderr)

            # 3. Tampered layer diff_id
            art_bad_diff = root / "bad_diff"
            art_bad_diff.mkdir()
            _make_config_bound_oci_archive(art_bad_diff, new_ref, tamper_diff_id=True)
            r3 = subprocess.run(
                ["python3", str(SCRIPTS_DIR / "verify-oci-archive.py"), str(art_bad_diff)],
                capture_output=True,
                text=True,
            )
            self.assertNotEqual(r3.returncode, 0)
            self.assertIn("diff_id mismatch", r3.stderr)

            # 4. Wrong platform (arm64 instead of amd64)
            art_arm64 = root / "arm64"
            art_arm64.mkdir()
            _make_config_bound_oci_archive(art_arm64, new_ref, override_arch="arm64")
            r4 = subprocess.run(
                ["python3", str(SCRIPTS_DIR / "verify-oci-archive.py"), str(art_arm64)],
                capture_output=True,
                text=True,
            )
            self.assertNotEqual(r4.returncode, 0)
            self.assertIn("linux/arm64", r4.stderr)

            # 5. Mismatched OCI index tag annotation
            art_bad_tag = root / "bad_tag"
            art_bad_tag.mkdir()
            _make_config_bound_oci_archive(art_bad_tag, new_ref, override_tag_annotation="other-tag")
            r5 = subprocess.run(
                ["python3", str(SCRIPTS_DIR / "verify-oci-archive.py"), str(art_bad_tag)],
                capture_output=True,
                text=True,
            )
            self.assertNotEqual(r5.returncode, 0)
            self.assertIn("annotation", r5.stderr)

            # 6. Mismatched image-ref.txt against RepoTags
            art_bad_ref = root / "bad_ref"
            art_bad_ref.mkdir()
            _make_config_bound_oci_archive(art_bad_ref, new_ref)
            (art_bad_ref / "image-ref.txt").write_text("gemini-hub:wrong-ref\n", encoding="utf-8")
            r6 = subprocess.run(
                ["python3", str(SCRIPTS_DIR / "verify-oci-archive.py"), str(art_bad_ref)],
                capture_output=True,
                text=True,
            )
            self.assertNotEqual(r6.returncode, 0)
            self.assertIn("RepoTags", r6.stderr)

    def test_pkg01_concatenated_gzip_members_and_trailer_validation(self) -> None:
        new_ref = "ghcr.io/example/gemini-hub:ffffffffffffffffffffffffffffffffffffffff-gemini-hub"
        part1 = b"first-gzip-member-tar-payload-" * 32
        part2 = b"second-gzip-member-tar-payload-" * 32
        concat_gz = gzip.compress(part1) + gzip.compress(part2)
        all_members_diff_id = "sha256:" + hashlib.sha256(part1 + part2).hexdigest()
        first_only_diff_id = "sha256:" + hashlib.sha256(part1).hexdigest()

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)

            # 1. Positive: concatenated gzip members with all-members diff_id MUST pass
            art_ok = root / "concat_ok"
            art_ok.mkdir()
            ci_id, cfg_digest = _make_custom_gzip_oci_archive(
                art_ok,
                new_ref,
                layer_blob=concat_gz,
                expected_diff_id=all_members_diff_id,
            )
            r_ok = subprocess.run(
                ["python3", str(SCRIPTS_DIR / "verify-oci-archive.py"), str(art_ok), "--write-runtime-id"],
                capture_output=True,
                text=True,
            )
            self.assertEqual(r_ok.returncode, 0, r_ok.stderr)
            self.assertEqual((art_ok / "image-id.txt").read_text(encoding="utf-8").strip(), ci_id)
            self.assertEqual((art_ok / "runtime-image-id.txt").read_text(encoding="utf-8").strip(), cfg_digest)

            # 2. Negative: concatenated gzip members with first-member-only diff_id MUST fail
            art_first_only = root / "concat_first_only"
            art_first_only.mkdir()
            _make_custom_gzip_oci_archive(
                art_first_only,
                new_ref,
                layer_blob=concat_gz,
                expected_diff_id=first_only_diff_id,
            )
            r_first = subprocess.run(
                ["python3", str(SCRIPTS_DIR / "verify-oci-archive.py"), str(art_first_only)],
                capture_output=True,
                text=True,
            )
            self.assertNotEqual(r_first.returncode, 0)
            self.assertIn("diff_id mismatch", r_first.stderr)

            # 3. Negative: truncated gzip footer (matching descriptor digest/size) MUST fail
            single_gz = gzip.compress(part1)
            for label, trunc_blob in (
                ("trunc_1", single_gz[:-1]),
                ("trunc_4", single_gz[:-4]),
                ("trunc_8", single_gz[:-8]),
            ):
                art_trunc = root / label
                art_trunc.mkdir()
                _make_custom_gzip_oci_archive(
                    art_trunc,
                    new_ref,
                    layer_blob=trunc_blob,
                    expected_diff_id=first_only_diff_id,
                )
                r_trunc = subprocess.run(
                    ["python3", str(SCRIPTS_DIR / "verify-oci-archive.py"), str(art_trunc)],
                    capture_output=True,
                    text=True,
                )
                self.assertNotEqual(r_trunc.returncode, 0, f"{label} unexpectedly passed")

            # 4. Negative: corrupt gzip CRC32 trailer and corrupt ISIZE trailer MUST fail
            bad_crc_blob = single_gz[:-8] + bytes([single_gz[-8] ^ 0xFF]) + single_gz[-7:]
            bad_isize_blob = single_gz[:-1] + bytes([single_gz[-1] ^ 0x01])
            for label, corrupt_blob in (("bad_crc", bad_crc_blob), ("bad_isize", bad_isize_blob)):
                art_corrupt = root / label
                art_corrupt.mkdir()
                _make_custom_gzip_oci_archive(
                    art_corrupt,
                    new_ref,
                    layer_blob=corrupt_blob,
                    expected_diff_id=first_only_diff_id,
                )
                r_corrupt = subprocess.run(
                    ["python3", str(SCRIPTS_DIR / "verify-oci-archive.py"), str(art_corrupt)],
                    capture_output=True,
                    text=True,
                )
                self.assertNotEqual(r_corrupt.returncode, 0, f"{label} unexpectedly passed")

    def test_pkg01_config_to_manifest_upgrade_succeeds_and_records_evidence(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            deploy = root / "deploy"
            art = root / "art"
            mock_bin = root / "bin"
            mock_state = root / "state"
            deploy.mkdir()
            art.mkdir()
            mock_state.mkdir()
            _write_mock_docker(mock_bin, mock_state)

            prev_ref = "gemini-hub:aaaaaaa-gemini-hub"
            _create_synthetic_hub_deploy(deploy, prev_ref)

            new_ref = "gemini-hub:0123456789abcdef0123456789abcdef01234567-gemini-hub"
            recorded_id, cfg_digest, manifest_digest = _make_config_bound_oci_archive(art, new_ref)
            self.assertEqual(recorded_id, cfg_digest)
            self.assertNotEqual(manifest_digest, cfg_digest)

            orig_image_id_bytes = (art / "image-id.txt").read_bytes()
            orig_checksums_bytes = (art / "SHA256SUMS").read_bytes()

            # Server Docker 29 containerd store returns OCI manifest digest for .Id
            (mock_state / "load-image-ref.txt").write_text(new_ref + "\n", encoding="utf-8")
            (mock_state / "load-image-id.txt").write_text(manifest_digest + "\n", encoding="utf-8")

            env = os.environ.copy()
            env["PATH"] = f"{mock_bin}:{env['PATH']}"
            with _HealthServer() as srv:
                env["HUB_HEALTH_URL"] = srv.url
                r = subprocess.run(
                    [str(SCRIPTS_DIR / "upgrade.sh"), "--dir", str(deploy), "--artifact-dir", str(art)],
                    env=env,
                    capture_output=True,
                    text=True,
                )
            self.assertEqual(r.returncode, 0, r.stderr + "\n" + r.stdout)
            self.assertIn(f"APP_IMAGE={new_ref}", (deploy / ".env").read_text(encoding="utf-8"))

            # Original CI files untouched; separate runtime evidence recorded in .rollback/
            self.assertEqual((art / "image-id.txt").read_bytes(), orig_image_id_bytes)
            self.assertEqual((art / "SHA256SUMS").read_bytes(), orig_checksums_bytes)
            self.assertFalse((art / "runtime-image-id.txt").exists())

            rollback_dir = deploy / ".rollback"
            self.assertEqual((rollback_dir / "current-image-id.txt").read_text(encoding="utf-8").strip(), manifest_digest)
            self.assertEqual((rollback_dir / "current-ci-image-id.txt").read_text(encoding="utf-8").strip(), cfg_digest)
            evidence = (rollback_dir / "current-runtime-id-evidence.txt").read_text(encoding="utf-8")
            self.assertIn(f"ci_image_id={cfg_digest}", evidence)
            self.assertIn(f"loaded_runtime_id={manifest_digest}", evidence)
            self.assertIn("verification_mode=verified-chain-override", evidence)
            self.assertIn(f"Verified runtime ID {manifest_digest} (manifest)", evidence)

    def test_pkg01_bidirectional_index_manifest_config_chain_validation(self) -> None:
        ref = "ghcr.io/example/gemini-hub:fedcba9876543210fedcba9876543210fedcba98-gemini-hub"
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for mode in ("config", "index"):
                art = root / f"art_{mode}"
                art.mkdir()
                digests = _make_multi_descriptor_oci_archive(art, ref, bind_to=mode)

                # Config, amd64 manifest, and matched parent index are all cryptographically linked
                for role, key in (("config", "config"), ("manifest", "manifest"), ("index", "index")):
                    r_ok = subprocess.run(
                        [
                            "python3",
                            str(SCRIPTS_DIR / "verify-oci-archive.py"),
                            str(art),
                            "--expected-runtime-id",
                            digests[key],
                        ],
                        capture_output=True,
                        text=True,
                    )
                    self.assertEqual(r_ok.returncode, 0, f"{mode}/{role} failed: {r_ok.stderr}")
                    self.assertIn(f"({role})", r_ok.stdout)

                # Unrelated descriptors (arm64 manifest, attestation, random digest, malformed digest) must fail
                for bad_val in (
                    digests["arm64_manifest"],
                    digests["attestation"],
                    "sha256:" + "9" * 64,
                    "not-a-digest",
                ):
                    r_bad = subprocess.run(
                        [
                            "python3",
                            str(SCRIPTS_DIR / "verify-oci-archive.py"),
                            str(art),
                            "--expected-runtime-id",
                            bad_val,
                        ],
                        capture_output=True,
                        text=True,
                    )
                    self.assertNotEqual(r_bad.returncode, 0, f"{mode} unexpectedly accepted {bad_val}")

    def test_pkg01_upgrade_rejects_unrelated_and_classic_divergent_runtime_ids(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            prev_ref = "gemini-hub:aaaaaaa-gemini-hub"
            new_ref = "gemini-hub:8888888888888888888888888888888888888888-gemini-hub"

            # 1. Config-bound OCI archive where docker load returns unrelated, arm64, or attestation digest
            art_oci = root / "art_oci"
            art_oci.mkdir()
            digests = _make_multi_descriptor_oci_archive(art_oci, new_ref, bind_to="config")

            for label, bad_loaded_id in (
                ("unrelated", "sha256:" + "9" * 64),
                ("arm64_manifest", digests["arm64_manifest"]),
                ("attestation", digests["attestation"]),
            ):
                deploy = root / f"deploy_{label}"
                mock_bin = root / f"bin_{label}"
                mock_state = root / f"state_{label}"
                deploy.mkdir()
                mock_state.mkdir()
                _write_mock_docker(mock_bin, mock_state)
                _create_synthetic_hub_deploy(deploy, prev_ref)
                (mock_state / "load-image-ref.txt").write_text(new_ref + "\n", encoding="utf-8")
                (mock_state / "load-image-id.txt").write_text(bad_loaded_id + "\n", encoding="utf-8")

                env = os.environ.copy()
                env["PATH"] = f"{mock_bin}:{env['PATH']}"
                r = subprocess.run(
                    [str(SCRIPTS_DIR / "upgrade.sh"), "--dir", str(deploy), "--artifact-dir", str(art_oci)],
                    env=env,
                    capture_output=True,
                    text=True,
                )
                self.assertNotEqual(r.returncode, 0, f"{label} unexpectedly passed upgrade")
                self.assertIn("not cryptographically linked", r.stderr)
                self.assertIn(f"APP_IMAGE={prev_ref}", (deploy / ".env").read_text(encoding="utf-8"))
                self.assertFalse((deploy / ".rollback" / "current-runtime-id-evidence.txt").exists())
                calls = [
                    json.loads(line)
                    for line in (mock_state / "docker-calls.jsonl").read_text(encoding="utf-8").splitlines()
                ]
                self.assertFalse(any(c["args"][:2] == ["compose", "up"] for c in calls))

            # 2. Classic Docker archive (matching image-id.txt) where docker load returns divergent .Id must fail
            art_classic = root / "art_classic"
            art_classic.mkdir()
            _make_classic_archive(art_classic, new_ref)
            deploy_cls = root / "deploy_classic_bad"
            mock_bin_cls = root / "bin_classic_bad"
            mock_state_cls = root / "state_classic_bad"
            deploy_cls.mkdir()
            mock_state_cls.mkdir()
            _write_mock_docker(mock_bin_cls, mock_state_cls)
            _create_synthetic_hub_deploy(deploy_cls, prev_ref)
            (mock_state_cls / "load-image-ref.txt").write_text(new_ref + "\n", encoding="utf-8")
            (mock_state_cls / "load-image-id.txt").write_text(("sha256:" + "7" * 64) + "\n", encoding="utf-8")

            env_cls = os.environ.copy()
            env_cls["PATH"] = f"{mock_bin_cls}:{env_cls['PATH']}"
            r_cls = subprocess.run(
                [str(SCRIPTS_DIR / "upgrade.sh"), "--dir", str(deploy_cls), "--artifact-dir", str(art_classic)],
                env=env_cls,
                capture_output=True,
                text=True,
            )
            self.assertNotEqual(r_cls.returncode, 0)
            self.assertIn("not cryptographically linked", r_cls.stderr)
            self.assertIn(f"APP_IMAGE={prev_ref}", (deploy_cls / ".env").read_text(encoding="utf-8"))
            calls_cls = [
                json.loads(line)
                for line in (mock_state_cls / "docker-calls.jsonl").read_text(encoding="utf-8").splitlines()
            ]
            self.assertFalse(any(c["args"][:2] == ["compose", "up"] for c in calls_cls))

    # --- PKG-02 ---

    def test_pkg02_restore_rejects_unrelated_tar_without_stopping_or_changing_data(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            deploy = root / "deploy"
            mock_bin = root / "bin"
            mock_state = root / "state"
            deploy.mkdir()
            mock_state.mkdir()
            _write_mock_docker(mock_bin, mock_state)
            (mock_state / "running.txt").write_text("true", encoding="utf-8")

            mkm, secret_token = _create_synthetic_hub_deploy(deploy, "ghcr.io/example/gemini-hub:aaaaaaa-gemini-hub")

            bad_tar = root / "unrelated.tar.gz"
            with tarfile.open(bad_tar, "w:gz") as tf:
                payload = b"wrong-archive\n"
                ti = tarfile.TarInfo("unrelated.txt")
                ti.size = len(payload)
                tf.addfile(ti, io.BytesIO(payload))
            Path(f"{bad_tar}.sha256").write_text(f"{_sha256_file(bad_tar)}  {bad_tar.name}\n", encoding="utf-8")

            env = os.environ.copy()
            env["PATH"] = f"{mock_bin}:{env['PATH']}"
            r = subprocess.run(
                [str(SCRIPTS_DIR / "restore.sh"), "--dir", str(deploy), "--archive", str(bad_tar), "--yes"],
                env=env,
                capture_output=True,
                text=True,
            )
            self.assertNotEqual(r.returncode, 0)
            self.assertIn("unexpected entry", r.stderr)
            self.assertFalse((deploy / "data" / "unrelated.txt").exists())
            self.assertFalse((mock_state / "docker-calls.jsonl").exists(), "Must not call docker stop before validation")

            db = HubDatabase(deploy / "data" / "hub.db")
            acc = db.get_account("acc-synthetic")
            self.assertIsNotNone(acc)
            self.assertIn(secret_token, mkm.decrypt(acc.encrypted_cookies, aad=f"account:{acc.id}"))
            db.close()

    def test_pkg02_restore_rejects_non_hub_sqlite_corrupt_db_and_path_traversal(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            deploy = root / "deploy"
            deploy.mkdir()
            _create_synthetic_hub_deploy(deploy, "ghcr.io/example/gemini-hub:aaaaaaa-gemini-hub")

            # 1. Valid SQLite file lacking Gemini Hub tables
            non_hub_db = root / "nonhub.db"
            conn = sqlite3.connect(non_hub_db)
            conn.execute("CREATE TABLE preserved (id INTEGER PRIMARY KEY, val TEXT)")
            conn.execute("INSERT INTO preserved (val) VALUES ('keep')")
            conn.commit()
            conn.close()

            non_hub_tar = root / "nonhub.tar.gz"
            with tarfile.open(non_hub_tar, "w:gz") as tf:
                tf.add(non_hub_db, arcname="hub.db")
            r1 = subprocess.run(
                [str(SCRIPTS_DIR / "restore.sh"), "--dir", str(deploy), "--archive", str(non_hub_tar), "--yes"],
                capture_output=True,
                text=True,
            )
            self.assertNotEqual(r1.returncode, 0)
            self.assertIn("not a valid Gemini Hub database", r1.stderr)

            # 2. Path traversal disguised with leading ./../
            trav_tar = root / "trav.tar.gz"
            with tarfile.open(trav_tar, "w:gz") as tf:
                payload = b"evil\n"
                ti = tarfile.TarInfo("./../escape.txt")
                ti.size = len(payload)
                tf.addfile(ti, io.BytesIO(payload))
            r2 = subprocess.run(
                [str(SCRIPTS_DIR / "restore.sh"), "--dir", str(deploy), "--archive", str(trav_tar), "--yes"],
                capture_output=True,
                text=True,
            )
            self.assertNotEqual(r2.returncode, 0)
            self.assertIn("traversal", r2.stderr)

            # 3. Corrupt hub.db bytes
            corrupt_tar = root / "corrupt.tar.gz"
            with tarfile.open(corrupt_tar, "w:gz") as tf:
                payload = b"not-sqlite-at-all"
                ti = tarfile.TarInfo("hub.db")
                ti.size = len(payload)
                tf.addfile(ti, io.BytesIO(payload))
            r3 = subprocess.run(
                [str(SCRIPTS_DIR / "restore.sh"), "--dir", str(deploy), "--archive", str(corrupt_tar), "--yes"],
                capture_output=True,
                text=True,
            )
            self.assertNotEqual(r3.returncode, 0)

    def test_pkg02_empty_backup_requires_explicit_flags_on_backup_and_restore(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            deploy = root / "deploy"
            deploy.mkdir()
            shutil.copy2(REPO_ROOT / "compose.yaml", deploy / "compose.yaml")
            shutil.copy2(REPO_ROOT / ".env.example", deploy / ".env.example")
            subprocess.run(
                [str(SCRIPTS_DIR / "init-prod.sh"), "--dir", str(deploy), "--skip-admin"],
                check=True,
                capture_output=True,
            )

            # Without --allow-empty, backup.sh rejects missing hub.db
            r_no_empty = subprocess.run(
                [str(SCRIPTS_DIR / "backup.sh"), "--dir", str(deploy)],
                capture_output=True,
                text=True,
            )
            self.assertNotEqual(r_no_empty.returncode, 0)

            # With --allow-empty, creates explicit empty-manifest backup
            r_empty = subprocess.run(
                [str(SCRIPTS_DIR / "backup.sh"), "--dir", str(deploy), "--allow-empty"],
                capture_output=True,
                text=True,
            )
            self.assertEqual(r_empty.returncode, 0, r_empty.stderr)
            empty_archive = next((deploy / "backups").glob("gemini-hub-data-*.tar.gz"))

            # restore.sh refuses empty archive unless --allow-empty-db is passed
            r_refuse = subprocess.run(
                [str(SCRIPTS_DIR / "restore.sh"), "--dir", str(deploy), "--archive", str(empty_archive), "--yes"],
                capture_output=True,
                text=True,
            )
            self.assertNotEqual(r_refuse.returncode, 0)
            self.assertIn("--allow-empty-db", r_refuse.stderr)

            r_allow = subprocess.run(
                [
                    str(SCRIPTS_DIR / "restore.sh"),
                    "--dir",
                    str(deploy),
                    "--archive",
                    str(empty_archive),
                    "--allow-empty-db",
                    "--yes",
                ],
                capture_output=True,
                text=True,
            )
            self.assertEqual(r_allow.returncode, 0, r_allow.stderr)
            self.assertFalse((deploy / "data" / "backup-manifest.json").exists())

    # --- PKG-03 ---

    def test_pkg03_rollback_with_restore_stops_restores_switches_then_starts_good_image(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            deploy = root / "deploy"
            mock_bin = root / "bin"
            mock_state = root / "state"
            deploy.mkdir()
            mock_state.mkdir()
            _write_mock_docker(mock_bin, mock_state)

            good_ref = "ghcr.io/example/gemini-hub:aaaaaaa-gemini-hub"
            bad_ref = "ghcr.io/example/gemini-hub:bbbbbbb-gemini-hub"
            good_id = "sha256:" + "a" * 64
            bad_id = "sha256:" + "b" * 64

            (mock_state / "images.json").write_text(
                json.dumps(
                    {
                        good_ref: {"Id": good_id, "Arch": "linux/amd64"},
                        bad_ref: {"Id": bad_id, "Arch": "linux/amd64"},
                    }
                ),
                encoding="utf-8",
            )
            (mock_state / "running.txt").write_text("true", encoding="utf-8")
            (mock_state / "fail-up-on-image.txt").write_text(bad_ref + "\n", encoding="utf-8")

            mkm, secret_token = _create_synthetic_hub_deploy(deploy, bad_ref)

            # Take valid offline backup (temporarily mark stopped so backup doesn't exec into mock container)
            (mock_state / "running.txt").write_text("false", encoding="utf-8")
            subprocess.run(
                [str(SCRIPTS_DIR / "backup.sh"), "--dir", str(deploy)],
                env={**os.environ, "PATH": f"{mock_bin}:{os.environ['PATH']}"},
                check=True,
                capture_output=True,
            )
            backup_archive = next((deploy / "backups").glob("gemini-hub-data-*.tar.gz"))

            # Simulate broken/mutated DB + running bad image + rollback pointer to good image
            (deploy / "data" / "hub.db").write_bytes(b"corrupted-by-bad-release")
            (mock_state / "running.txt").write_text("true", encoding="utf-8")
            (mock_state / "docker-calls.jsonl").unlink(missing_ok=True)
            (deploy / ".rollback" / "prev-image-ref.txt").write_text(good_ref + "\n", encoding="utf-8")
            (deploy / ".rollback" / "prev-image-id.txt").write_text(good_id + "\n", encoding="utf-8")

            env = os.environ.copy()
            env["PATH"] = f"{mock_bin}:{env['PATH']}"
            with _HealthServer() as srv:
                env["HUB_HEALTH_URL"] = srv.url
                r = subprocess.run(
                    [
                        str(SCRIPTS_DIR / "rollback.sh"),
                        "--dir",
                        str(deploy),
                        "--restore-archive",
                        str(backup_archive),
                        "--yes",
                    ],
                    env=env,
                    capture_output=True,
                    text=True,
                )

            self.assertEqual(r.returncode, 0, r.stderr)
            calls = [
                json.loads(line)
                for line in (mock_state / "docker-calls.jsonl").read_text(encoding="utf-8").splitlines()
            ]
            up_calls = [c for c in calls if c["args"][:2] == ["compose", "up"]]
            self.assertEqual(len(up_calls), 1)
            self.assertEqual(up_calls[0]["app_image"], good_ref)

            stop_idx = next(i for i, c in enumerate(calls) if c["args"][:2] == ["compose", "stop"])
            up_idx = next(i for i, c in enumerate(calls) if c["args"][:2] == ["compose", "up"])
            self.assertLess(stop_idx, up_idx)

            self.assertIn(f"APP_IMAGE={good_ref}", (deploy / ".env").read_text(encoding="utf-8"))
            db = HubDatabase(deploy / "data" / "hub.db")
            acc = db.get_account("acc-synthetic")
            self.assertIsNotNone(acc)
            self.assertIn(secret_token, mkm.decrypt(acc.encrypted_cookies, aad=f"account:{acc.id}"))
            db.close()

    def test_pkg03_rollback_never_starts_bad_image_even_if_target_start_fails(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            deploy = root / "deploy"
            mock_bin = root / "bin"
            mock_state = root / "state"
            deploy.mkdir()
            mock_state.mkdir()
            _write_mock_docker(mock_bin, mock_state)

            good_ref = "ghcr.io/example/gemini-hub:aaaaaaa-gemini-hub"
            bad_ref = "ghcr.io/example/gemini-hub:bbbbbbb-gemini-hub"
            good_id = "sha256:" + "a" * 64
            bad_id = "sha256:" + "b" * 64

            (mock_state / "images.json").write_text(
                json.dumps(
                    {
                        good_ref: {"Id": good_id, "Arch": "linux/amd64"},
                        bad_ref: {"Id": bad_id, "Arch": "linux/amd64"},
                    }
                ),
                encoding="utf-8",
            )
            _create_synthetic_hub_deploy(deploy, bad_ref)
            subprocess.run(
                [str(SCRIPTS_DIR / "backup.sh"), "--dir", str(deploy)],
                check=True,
                capture_output=True,
            )
            backup_archive = next((deploy / "backups").glob("gemini-hub-data-*.tar.gz"))

            # Fail compose up on BOTH bad_ref and good_ref -> bad_ref must STILL never be started
            (mock_state / "running.txt").write_text("true", encoding="utf-8")
            (mock_state / "fail-up-on-image.txt").write_text(f"{bad_ref}\n{good_ref}\n", encoding="utf-8")
            (deploy / ".rollback" / "prev-image-ref.txt").write_text(good_ref + "\n", encoding="utf-8")
            (deploy / ".rollback" / "prev-image-id.txt").write_text(good_id + "\n", encoding="utf-8")

            env = os.environ.copy()
            env["PATH"] = f"{mock_bin}:{env['PATH']}"
            r = subprocess.run(
                [
                    str(SCRIPTS_DIR / "rollback.sh"),
                    "--dir",
                    str(deploy),
                    "--restore-archive",
                    str(backup_archive),
                    "--yes",
                ],
                env=env,
                capture_output=True,
                text=True,
            )
            self.assertNotEqual(r.returncode, 0)
            calls = [
                json.loads(line)
                for line in (mock_state / "docker-calls.jsonl").read_text(encoding="utf-8").splitlines()
            ]
            up_images = [c["app_image"] for c in calls if c["args"][:2] == ["compose", "up"]]
            self.assertEqual(up_images, [good_ref])
            self.assertNotIn(bad_ref, up_images)
            self.assertEqual((mock_state / "running.txt").read_text(encoding="utf-8").strip(), "false")

    def test_pkg03_rollback_invalid_archive_aborts_before_stop_or_env_change(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            deploy = root / "deploy"
            mock_bin = root / "bin"
            mock_state = root / "state"
            deploy.mkdir()
            mock_state.mkdir()
            _write_mock_docker(mock_bin, mock_state)

            good_ref = "ghcr.io/example/gemini-hub:aaaaaaa-gemini-hub"
            bad_ref = "ghcr.io/example/gemini-hub:bbbbbbb-gemini-hub"
            good_id = "sha256:" + "a" * 64
            (mock_state / "images.json").write_text(
                json.dumps({good_ref: {"Id": good_id, "Arch": "linux/amd64"}}),
                encoding="utf-8",
            )
            (mock_state / "running.txt").write_text("true", encoding="utf-8")

            mkm, secret_token = _create_synthetic_hub_deploy(deploy, bad_ref)
            (deploy / ".rollback" / "prev-image-ref.txt").write_text(good_ref + "\n", encoding="utf-8")
            (deploy / ".rollback" / "prev-image-id.txt").write_text(good_id + "\n", encoding="utf-8")

            wrong_tar = root / "wrong.tar.gz"
            with tarfile.open(wrong_tar, "w:gz") as tf:
                payload = b"wrong\n"
                ti = tarfile.TarInfo("wrong.txt")
                ti.size = len(payload)
                tf.addfile(ti, io.BytesIO(payload))

            env = os.environ.copy()
            env["PATH"] = f"{mock_bin}:{env['PATH']}"
            r = subprocess.run(
                [
                    str(SCRIPTS_DIR / "rollback.sh"),
                    "--dir",
                    str(deploy),
                    "--restore-archive",
                    str(wrong_tar),
                    "--yes",
                ],
                env=env,
                capture_output=True,
                text=True,
            )
            self.assertNotEqual(r.returncode, 0)
            self.assertIn(f"APP_IMAGE={bad_ref}", (deploy / ".env").read_text(encoding="utf-8"))
            self.assertEqual((mock_state / "running.txt").read_text(encoding="utf-8").strip(), "true")

            calls = (
                [
                    json.loads(line)
                    for line in (mock_state / "docker-calls.jsonl").read_text(encoding="utf-8").splitlines()
                ]
                if (mock_state / "docker-calls.jsonl").is_file()
                else []
            )
            self.assertFalse(any(c["args"][:2] == ["compose", "stop"] for c in calls))
            db = HubDatabase(deploy / "data" / "hub.db")
            acc = db.get_account("acc-synthetic")
            self.assertIsNotNone(acc)
            self.assertIn(secret_token, mkm.decrypt(acc.encrypted_cookies, aad=f"account:{acc.id}"))
            db.close()


if __name__ == "__main__":
    unittest.main()
