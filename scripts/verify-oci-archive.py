#!/usr/bin/env python3
"""Verify OCI / Docker archive identity chain and emit runtime-image-id.txt.

Supports three legitimate archive identity layouts and bidirectional runtime identity
verification (index <-> manifest <-> config):
1. Classic Docker archive (without OCI `index.json`):
   - `manifest.json` config digest MUST equal `image-id.txt`.
   - Never emits `runtime-image-id.txt` and never allows runtime override.
2. Index-bound OCI archive (`index.json` present, `image-id.txt` equals a top-level OCI
   index or manifest descriptor digest):
   - Verifies full index -> unique target platform manifest -> config -> every layer
     SHA256/size/diff_id -> Docker `manifest.json` alignment.
   - When `image-id.txt != config_digest`, `--write-runtime-id` emits `runtime-image-id.txt`
     and `SHA256SUMS.runtime` without altering `image-id.txt` or `SHA256SUMS`.
3. Config-bound OCI archive (`index.json` present, `image-id.txt` equals the resolved
   target platform `config_digest`, e.g., `docker save` on Docker Desktop / classic `.Id`):
   - Verifies full `index.json` -> unique matching manifest (and tag annotation if present)
     -> config blob digest/size/platform (`== image-id.txt`) -> every layer SHA256/size/diff_id
     -> Docker `manifest.json` (`RepoTags`, `Config`, `Layers`, `LayerSources`).
   - With `--expected-runtime-id DIGEST`, validates server `.Id` (such as Docker 29 containerd
     OCI manifest digest, verified config digest, or verified matched parent index digest)
     strictly against the verified cryptographic chain without rewriting `image-id.txt`.
"""

from __future__ import annotations

import argparse
from dataclasses import dataclass
import gzip
import hashlib
import json
import re
import sys
import tarfile
from pathlib import Path
from typing import IO, Any

_DIGEST_RE = re.compile(r"^sha256:[0-9a-f]{64}$")
_CHUNK_SIZE = 1024 * 1024


def _sha256_bytes(data: bytes) -> str:
    return "sha256:" + hashlib.sha256(data).hexdigest()


class _HashingStream:
    """Single-pass non-seekable reader hashing every compressed byte read from `raw`."""

    def __init__(self, raw: IO[bytes], prefix: bytes = b"") -> None:
        self._raw = raw
        self._buf = prefix
        self.hash = hashlib.sha256()
        self.size = 0

    def readable(self) -> bool:
        return True

    def seekable(self) -> bool:
        return False

    def read(self, n: int | None = -1) -> bytes:
        out = bytearray()
        if self._buf:
            if n is None or n < 0:
                out.extend(self._buf)
                self._buf = b""
            else:
                take = min(n, len(self._buf))
                out.extend(self._buf[:take])
                self._buf = self._buf[take:]
        if n is None or n < 0:
            rest = self._raw.read()
            if rest:
                out.extend(rest)
        elif len(out) < n:
            rest = self._raw.read(n - len(out))
            if rest:
                out.extend(rest)
        data = bytes(out)
        if data:
            self.hash.update(data)
            self.size += len(data)
        return data

    def read1(self, n: int = -1) -> bytes:
        return self.read(n)


def _sha256_tar_stream(fileobj: IO[bytes]) -> tuple[str, str, int]:
    """Stream-compute (compressed_sha256, uncompressed_diff_id_sha256, compressed_size).

    Uses streaming `gzip.GzipFile` so multi-member concatenated gzip layers, CRC32/ISIZE
    trailers, and truncated gzip streams are fully validated in O(1) memory while still
    supporting uncompressed tar layers.
    """
    first = fileobj.read(2)
    if not first:
        empty = _sha256_bytes(b"")
        return empty, empty, 0

    diff_hash = hashlib.sha256()

    if first == b"\x1f\x8b":
        hstream = _HashingStream(fileobj, prefix=first)
        with gzip.GzipFile(fileobj=hstream, mode="rb") as gz:  # type: ignore[arg-type]
            while True:
                chunk = gz.read(_CHUNK_SIZE)
                if not chunk:
                    break
                diff_hash.update(chunk)
        # Drain any trailing zero-padding bytes so compressed digest/size cover the full member
        while True:
            rem = hstream.read(_CHUNK_SIZE)
            if not rem:
                break
        return (
            "sha256:" + hstream.hash.hexdigest(),
            "sha256:" + diff_hash.hexdigest(),
            hstream.size,
        )

    comp_hash = hashlib.sha256()
    comp_hash.update(first)
    diff_hash.update(first)
    total_size = len(first)
    while True:
        chunk = fileobj.read(_CHUNK_SIZE)
        if not chunk:
            break
        comp_hash.update(chunk)
        diff_hash.update(chunk)
        total_size += len(chunk)

    return (
        "sha256:" + comp_hash.hexdigest(),
        "sha256:" + diff_hash.hexdigest(),
        total_size,
    )


def _normalize_tar_name(name: str) -> str:
    cleaned = name
    while cleaned.startswith("./"):
        cleaned = cleaned[2:]
    return cleaned


def _open_member(tf: tarfile.TarFile, name: str) -> IO[bytes]:
    normalized = _normalize_tar_name(name)
    for candidate in (normalized, f"./{normalized}"):
        try:
            member = tf.getmember(candidate)
        except KeyError:
            continue
        if not member.isreg():
            raise ValueError(f"Tar member {name!r} is not a regular file.")
        extracted = tf.extractfile(member)
        if extracted is None:
            raise ValueError(f"Tar member {name!r} could not be extracted.")
        return extracted
    raise FileNotFoundError(f"Missing required member in image archive: {name!r}")


def _read_member(tf: tarfile.TarFile, name: str) -> bytes:
    with _open_member(tf, name) as fh:
        return fh.read()


def _blob_path(digest: str) -> str:
    if not _DIGEST_RE.fullmatch(digest):
        raise ValueError(f"Invalid sha256 digest format: {digest!r}")
    algo, hex_digest = digest.split(":", 1)
    return f"blobs/{algo}/{hex_digest}"


def _extract_tag(image_ref: str) -> str | None:
    if "@" in image_ref:
        return None
    last_slash = image_ref.rfind("/")
    colon = image_ref.rfind(":")
    if colon > last_slash:
        return image_ref[colon + 1 :]
    return None


def _is_attestation(desc: dict[str, Any]) -> bool:
    ann = desc.get("annotations") or {}
    return ann.get("vnd.docker.reference.type") == "attestation-manifest"


@dataclass(frozen=True)
class ArchiveIdentity:
    """Cryptographically verified identity chain for an image archive."""

    ci_id: str
    config_digest: str
    is_oci: bool
    manifest_digest: str | None = None
    index_digest: str | None = None

    def allowed_runtime_roles(self) -> dict[str, str]:
        roles: dict[str, str] = {self.config_digest: "config"}
        if self.is_oci:
            if self.manifest_digest is not None:
                roles.setdefault(self.manifest_digest, "manifest")
            if self.index_digest is not None:
                roles.setdefault(self.index_digest, "index")
        return roles


def _verify_descriptor_blob(tf: tarfile.TarFile, desc: dict[str, Any], label: str) -> bytes:
    digest = desc.get("digest", "")
    size = desc.get("size")
    if not _DIGEST_RE.fullmatch(digest) or not isinstance(size, int) or size < 0:
        raise ValueError(f"Invalid {label} descriptor: {desc!r}")
    blob = _read_member(tf, _blob_path(digest))
    if _sha256_bytes(blob) != digest or len(blob) != size:
        raise ValueError(f"{label} digest/size verification failed for {digest}.")
    return blob


def _verify_oci_manifest_chain(
    tf: tarfile.TarFile,
    img_manifest: dict[str, Any],
    *,
    config_digest: str,
    target_os: str,
    target_arch: str,
    diff_ids: list[str],
    docker_layers: list[str],
) -> None:
    oci_cfg_desc = img_manifest.get("config")
    if not isinstance(oci_cfg_desc, dict):
        raise ValueError("OCI manifest missing config descriptor.")
    oci_cfg_bytes = _verify_descriptor_blob(tf, oci_cfg_desc, "OCI config")
    if oci_cfg_desc["digest"] != config_digest:
        raise ValueError(
            f"OCI config digest {oci_cfg_desc['digest']} != Docker manifest config {config_digest}"
        )
    oci_cfg_doc = json.loads(oci_cfg_bytes.decode("utf-8"))
    if oci_cfg_doc.get("os") != target_os or oci_cfg_doc.get("architecture") != target_arch:
        raise ValueError(
            f"OCI config platform {oci_cfg_doc.get('os')}/{oci_cfg_doc.get('architecture')} != {target_os}/{target_arch}"
        )

    oci_layers = img_manifest.get("layers")
    if not isinstance(oci_layers, list) or len(oci_layers) != len(diff_ids):
        raise ValueError(
            f"OCI layer count mismatch against rootfs.diff_ids ({len(diff_ids)})."
        )
    for idx, l_desc in enumerate(oci_layers):
        if not isinstance(l_desc, dict) or not _DIGEST_RE.fullmatch(l_desc.get("digest", "")):
            raise ValueError(f"Invalid OCI layer[{idx}] descriptor: {l_desc!r}")
        expected_blob = _blob_path(l_desc["digest"])
        docker_layer_norm = _normalize_tar_name(docker_layers[idx])
        if docker_layer_norm.startswith("blobs/") and docker_layer_norm != expected_blob:
            raise ValueError(
                f"Docker manifest layer[{idx}] {docker_layer_norm!r} != OCI layer blob {expected_blob!r}"
            )
        with _open_member(tf, expected_blob) as lf:
            comp_digest, actual_diff_id, actual_size = _sha256_tar_stream(lf)
        if comp_digest != l_desc["digest"] or actual_size != l_desc.get("size"):
            raise ValueError(f"OCI layer[{idx}] compressed digest/size mismatch.")
        if actual_diff_id != diff_ids[idx]:
            raise ValueError(f"OCI layer[{idx}] diff_id mismatch against config.")


def verify_archive_identity(
    artifact_dir: Path,
    platform: str = "linux/amd64",
    *,
    require_oci: bool = False,
) -> ArchiveIdentity:
    archive = artifact_dir / "gemini-hub-linux-amd64.tar.gz"
    expected_ref = (artifact_dir / "image-ref.txt").read_text(encoding="utf-8").strip()
    expected_ci_id = (artifact_dir / "image-id.txt").read_text(encoding="utf-8").strip()
    if not expected_ref:
        raise ValueError("image-ref.txt is empty.")
    if not _DIGEST_RE.fullmatch(expected_ci_id):
        raise ValueError(f"image-id.txt must be a valid sha256 digest, got {expected_ci_id!r}")
    target_os, target_arch = platform.split("/", 1)
    expected_tag = _extract_tag(expected_ref)

    with tarfile.open(archive, mode="r:gz") as tf:
        members = {_normalize_tar_name(m.name) for m in tf.getmembers()}
        manifest_json = json.loads(_read_member(tf, "manifest.json").decode("utf-8"))
        if not isinstance(manifest_json, list) or len(manifest_json) != 1:
            raise ValueError("Docker manifest.json must contain exactly 1 image entry.")

        docker_entry = manifest_json[0]
        repo_tags = docker_entry.get("RepoTags") or []
        if expected_ref not in repo_tags:
            raise ValueError(f"Expected tag {expected_ref!r} not in RepoTags {repo_tags!r}")

        config_rel = docker_entry["Config"]
        config_bytes = _read_member(tf, config_rel)
        config_digest = _sha256_bytes(config_bytes)
        config_doc = json.loads(config_bytes.decode("utf-8"))

        if config_doc.get("os") != target_os or config_doc.get("architecture") != target_arch:
            raise ValueError(
                f"Config platform {config_doc.get('os')}/{config_doc.get('architecture')} != {platform}"
            )

        diff_ids = config_doc.get("rootfs", {}).get("diff_ids", [])
        docker_layers = docker_entry.get("Layers") or []
        if len(docker_layers) != len(diff_ids):
            raise ValueError(
                f"Layer count mismatch between manifest.json ({len(docker_layers)}) and rootfs.diff_ids ({len(diff_ids)})."
            )

        layer_sources = docker_entry.get("LayerSources") or {}
        for idx, (layer_path, expected_diff_id) in enumerate(zip(docker_layers, diff_ids, strict=True)):
            with _open_member(tf, layer_path) as lfh:
                comp_digest, actual_diff_id, actual_size = _sha256_tar_stream(lfh)
            if actual_diff_id != expected_diff_id:
                raise ValueError(
                    f"Docker layer[{idx}] diff_id mismatch: {actual_diff_id} != {expected_diff_id}"
                )
            if comp_digest in layer_sources:
                src_meta = layer_sources[comp_digest]
                if src_meta.get("digest") != comp_digest or src_meta.get("size") != actual_size:
                    raise ValueError(f"Docker LayerSources mismatch for layer[{idx}] ({comp_digest}).")

        if "index.json" not in members:
            if require_oci:
                raise ValueError(
                    "Runtime ID override requires a verified OCI archive with index.json; Classic Docker archive rejected."
                )
            if config_digest != expected_ci_id:
                raise ValueError(
                    f"Classic Docker config digest {config_digest} does not match image-id.txt {expected_ci_id}."
                )
            return ArchiveIdentity(
                ci_id=expected_ci_id,
                config_digest=config_digest,
                is_oci=False,
            )

        if "oci-layout" in members:
            layout_doc = json.loads(_read_member(tf, "oci-layout").decode("utf-8"))
            if layout_doc.get("imageLayoutVersion") != "1.0.0":
                raise ValueError(f"Unsupported oci-layout version: {layout_doc!r}")

        index_doc = json.loads(_read_member(tf, "index.json").decode("utf-8"))
        manifests = index_doc.get("manifests", [])
        if not isinstance(manifests, list) or not manifests:
            raise ValueError("OCI index.json contains no manifests.")

        matching_top = [m for m in manifests if m.get("digest") == expected_ci_id]
        if matching_top:
            if len(matching_top) != 1:
                raise ValueError(
                    f"OCI index.json must contain exactly 1 descriptor matching image-id.txt {expected_ci_id}, found {len(matching_top)}."
                )
            top_desc = matching_top[0]
            if _is_attestation(top_desc):
                raise ValueError("Matched top-level OCI descriptor is an attestation, not a runnable image.")
            top_blob_bytes = _verify_descriptor_blob(tf, top_desc, "Top-level OCI descriptor")
            top_json = json.loads(top_blob_bytes.decode("utf-8"))
            if "manifests" in top_json:
                platform_matches = [
                    m
                    for m in top_json["manifests"]
                    if m.get("platform", {}).get("os") == target_os
                    and m.get("platform", {}).get("architecture") == target_arch
                    and not _is_attestation(m)
                ]
                if len(platform_matches) != 1:
                    raise ValueError(
                        f"Expected exactly 1 {platform} manifest in OCI index, found {len(platform_matches)}"
                    )
                plat_desc = platform_matches[0]
                m_bytes = _verify_descriptor_blob(tf, plat_desc, "Platform OCI manifest")
                img_manifest = json.loads(m_bytes.decode("utf-8"))
                resolved_index_digest: str | None = top_desc["digest"]
                resolved_manifest_digest = plat_desc["digest"]
            else:
                plat = top_desc.get("platform")
                if isinstance(plat, dict) and (plat.get("os") or plat.get("architecture")):
                    if plat.get("os") != target_os or plat.get("architecture") != target_arch:
                        raise ValueError(
                            f"Matched OCI manifest platform {plat.get('os')}/{plat.get('architecture')} != {platform}"
                        )
                img_manifest = top_json
                resolved_index_digest = None
                resolved_manifest_digest = top_desc["digest"]

            _verify_oci_manifest_chain(
                tf,
                img_manifest,
                config_digest=config_digest,
                target_os=target_os,
                target_arch=target_arch,
                diff_ids=diff_ids,
                docker_layers=docker_layers,
            )
            return ArchiveIdentity(
                ci_id=expected_ci_id,
                config_digest=config_digest,
                is_oci=True,
                manifest_digest=resolved_manifest_digest,
                index_digest=resolved_index_digest,
            )

        # Config-bound OCI archive: image-id.txt equals config_digest (e.g., docker save with OCI layout).
        if config_digest != expected_ci_id:
            raise ValueError(
                f"Neither OCI index/manifest digest nor config digest {config_digest} matches image-id.txt {expected_ci_id}."
            )

        resolved_candidates: list[tuple[dict[str, Any], str, str | None]] = []
        for top_desc in manifests:
            if _is_attestation(top_desc):
                continue
            ann = top_desc.get("annotations") or {}
            ref_name = ann.get("org.opencontainers.image.ref.name")
            if expected_tag and ref_name is not None and ref_name != expected_tag:
                if len(manifests) == 1:
                    raise ValueError(
                        f"OCI index tag annotation {ref_name!r} does not match expected tag {expected_tag!r}."
                    )
                continue

            top_blob_bytes = _verify_descriptor_blob(tf, top_desc, "Top-level OCI descriptor")
            top_json = json.loads(top_blob_bytes.decode("utf-8"))
            if "manifests" in top_json:
                platform_matches = [
                    m
                    for m in top_json["manifests"]
                    if m.get("platform", {}).get("os") == target_os
                    and m.get("platform", {}).get("architecture") == target_arch
                    and not _is_attestation(m)
                ]
                if len(platform_matches) != 1:
                    raise ValueError(
                        f"Expected exactly 1 {platform} manifest in OCI index, found {len(platform_matches)}"
                    )
                plat_desc = platform_matches[0]
                m_bytes = _verify_descriptor_blob(tf, plat_desc, "Platform OCI manifest")
                candidate_manifest = json.loads(m_bytes.decode("utf-8"))
                cand_manifest_digest = plat_desc["digest"]
                cand_index_digest: str | None = top_desc["digest"]
            else:
                plat = top_desc.get("platform")
                if isinstance(plat, dict) and (plat.get("os") or plat.get("architecture")):
                    if plat.get("os") != target_os or plat.get("architecture") != target_arch:
                        if len(manifests) == 1:
                            raise ValueError(
                                f"OCI manifest platform {plat.get('os')}/{plat.get('architecture')} != {platform}"
                            )
                        continue
                candidate_manifest = top_json
                cand_manifest_digest = top_desc["digest"]
                cand_index_digest = None

            if (candidate_manifest.get("config") or {}).get("digest") == expected_ci_id:
                resolved_candidates.append((candidate_manifest, cand_manifest_digest, cand_index_digest))

        if len(resolved_candidates) != 1:
            raise ValueError(
                f"Expected exactly 1 OCI manifest bound to config digest {expected_ci_id}, found {len(resolved_candidates)}."
            )

        selected_manifest, resolved_manifest_digest, resolved_index_digest = resolved_candidates[0]
        _verify_oci_manifest_chain(
            tf,
            selected_manifest,
            config_digest=config_digest,
            target_os=target_os,
            target_arch=target_arch,
            diff_ids=diff_ids,
            docker_layers=docker_layers,
        )
        return ArchiveIdentity(
            ci_id=expected_ci_id,
            config_digest=config_digest,
            is_oci=True,
            manifest_digest=resolved_manifest_digest,
            index_digest=resolved_index_digest,
        )


def verify_archive(
    artifact_dir: Path,
    platform: str = "linux/amd64",
    *,
    require_oci: bool = False,
) -> tuple[str, str, bool]:
    identity = verify_archive_identity(artifact_dir, platform=platform, require_oci=require_oci)
    return identity.ci_id, identity.config_digest, identity.is_oci


def main() -> int:
    parser = argparse.ArgumentParser(description="Verify OCI/Docker image archive identity chain.")
    parser.add_argument("artifact_dir", type=Path, help="Directory containing downloaded artifact files.")
    parser.add_argument("--platform", default="linux/amd64", help="Expected platform (default: linux/amd64).")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--write-runtime-id",
        action="store_true",
        help="Write runtime-image-id.txt and SHA256SUMS.runtime in artifact_dir for verified OCI index archives.",
    )
    mode.add_argument(
        "--verify-runtime-id",
        action="store_true",
        help="Verify that an existing runtime-image-id.txt strictly matches the verified OCI archive config digest.",
    )
    parser.add_argument(
        "--expected-runtime-id",
        metavar="DIGEST",
        help=(
            "Verify that DIGEST matches a cryptographically linked runtime identity in the verified chain "
            "(config digest, verified selected platform manifest digest, or verified parent OCI index digest)."
        ),
    )
    args = parser.parse_args()

    if args.expected_runtime_id is not None and not _DIGEST_RE.fullmatch(args.expected_runtime_id):
        print(
            f"ERROR: --expected-runtime-id must be a valid sha256 digest, got {args.expected_runtime_id!r}",
            file=sys.stderr,
        )
        return 1

    try:
        identity = verify_archive_identity(
            args.artifact_dir,
            platform=args.platform,
            require_oci=args.verify_runtime_id,
        )
    except Exception as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1

    ci_id = identity.ci_id
    runtime_config_id = identity.config_digest
    is_oci = identity.is_oci

    print(f"Archive format  : {'OCI' if is_oci else 'Classic Docker'}")
    print(f"CI image-id.txt : {ci_id}")
    print(f"Runtime config  : {runtime_config_id}")
    if identity.manifest_digest is not None:
        print(f"OCI manifest    : {identity.manifest_digest}")
    if identity.index_digest is not None:
        print(f"OCI index       : {identity.index_digest}")

    if args.verify_runtime_id:
        rt_file = args.artifact_dir / "runtime-image-id.txt"
        if not rt_file.is_file():
            print(f"ERROR: Missing {rt_file}", file=sys.stderr)
            return 1
        recorded_rt_id = rt_file.read_text(encoding="utf-8").strip()
        if recorded_rt_id != runtime_config_id:
            print(
                f"ERROR: runtime-image-id.txt ({recorded_rt_id}) does not match verified archive config digest ({runtime_config_id}).",
                file=sys.stderr,
            )
            return 1
        print("[ok] Verified runtime-image-id.txt against full OCI identity chain")
        if args.expected_runtime_id is None:
            return 0

    if args.expected_runtime_id is not None:
        allowed_roles = identity.allowed_runtime_roles()
        role = allowed_roles.get(args.expected_runtime_id)
        if role is None:
            allowed_summary = ", ".join(f"{d} ({r})" for d, r in allowed_roles.items())
            print(
                f"ERROR: Expected runtime ID {args.expected_runtime_id} is not cryptographically linked to the verified "
                f"{'OCI' if is_oci else 'Classic Docker'} archive identity chain (allowed: {allowed_summary}).",
                file=sys.stderr,
            )
            return 1
        print(
            f"[ok] Verified runtime ID {args.expected_runtime_id} ({role}) against full "
            f"{'OCI' if is_oci else 'Classic Docker'} identity chain"
        )
        if not args.write_runtime_id:
            return 0

    if args.write_runtime_id:
        if not is_oci or ci_id == runtime_config_id:
            print("[info] Archive already identifies by config digest matching image-id.txt; no runtime-image-id.txt override emitted.")
            return 0
        rt_file = args.artifact_dir / "runtime-image-id.txt"
        rt_file.write_text(runtime_config_id + "\n", encoding="utf-8")
        digest = hashlib.sha256(rt_file.read_bytes()).hexdigest()
        (args.artifact_dir / "SHA256SUMS.runtime").write_text(
            f"{digest}  runtime-image-id.txt\n", encoding="utf-8"
        )
        print(f"Wrote {rt_file} and {args.artifact_dir / 'SHA256SUMS.runtime'}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
