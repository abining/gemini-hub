#!/usr/bin/env python3
"""Create a reproducible, credential-free AGPL-3.0 corresponding source tarball.

Strictly packages only an explicit allowlist of source, dependency lock, build,
and license files (`app/`, `hub/`, `web/`, `extension/` when present,
`scripts/` non-test utilities, `pyproject.toml`, `uv.lock`, `Dockerfile`,
`compose.yaml`, `.dockerignore`, `.gitignore`, `.env.example`, `README.md`,
`LICENSE`, `THIRD_PARTY_NOTICES.md`, and `.github/workflows/image.yml`).

Explicitly excludes `.env` / `.env.*` (except `.env.example`), `secrets/`,
runtime `data/`, `backups/`, `cookies/`, `work/`, `outputs/`, `specs/`, `tests/`,
caches, symlinks, hardlinks (`st_nlink > 1`), and the output archive itself.
"""

from __future__ import annotations

import argparse
import os
import stat
import sys
import tarfile
from pathlib import Path, PurePosixPath

ALLOWED_REQUIRED_FILES: tuple[str, ...] = (
    "pyproject.toml",
    "uv.lock",
    "Dockerfile",
    "compose.yaml",
    "LICENSE",
    "THIRD_PARTY_NOTICES.md",
)

ALLOWED_OPTIONAL_FILES: tuple[str, ...] = (
    ".dockerignore",
    ".gitignore",
    ".env.example",
    "README.md",
    ".github/workflows/image.yml",
)

ALLOWED_DIRS: tuple[str, ...] = (
    "app",
    "hub",
    "web",
    "scripts",
)

ALLOWED_OPTIONAL_DIRS: tuple[str, ...] = (
    "extension",
)

EXCLUDED_DIR_NAMES: frozenset[str] = frozenset(
    {
        "__pycache__",
        ".pytest_cache",
        ".ruff_cache",
        ".mypy_cache",
        ".venv",
        ".git",
        ".agents",
        ".specify",
        "secrets",
        "data",
        "backups",
        "cookies",
        "cache",
        ".rollback",
        "work",
        "outputs",
        "specs",
        "tests",
        "node_modules",
    }
)

EXCLUDED_EXACT_NAMES: frozenset[str] = frozenset({".DS_Store", ".env", "config.debug.yaml"})

EXCLUDED_SUFFIXES: tuple[str, ...] = (
    ".pyc",
    ".pyo",
    ".pyd",
    ".key",
    ".pem",
    ".crt",
    ".db",
    ".db-wal",
    ".db-shm",
    ".mdb",
    ".tar",
    ".tar.gz",
    ".tgz",
    ".zip",
    ".log",
)


def _is_forbidden(rel: PurePosixPath) -> bool:
    parts = rel.parts
    if any(part in EXCLUDED_DIR_NAMES or part in EXCLUDED_EXACT_NAMES for part in parts):
        return True
    name = rel.name
    if name.startswith(".env.") and name != ".env.example":
        return True
    if name.endswith(EXCLUDED_SUFFIXES):
        return True
    return False


def collect_allowlisted_files(
    root: Path,
    output_path: Path | None = None,
    *,
    require_extension: bool = False,
) -> list[tuple[Path, str]]:
    """Collect sorted `(source_path, archive_arcname)` pairs under `root`."""
    resolved_root = root.resolve()
    resolved_output = output_path.resolve() if output_path is not None else None
    collected: dict[str, Path] = {}

    def _add_file(src: Path, arc: str, *, required: bool = False) -> None:
        try:
            st = src.lstat()
        except OSError as exc:
            if required:
                raise FileNotFoundError(f"Missing required corresponding source file: {src}") from exc
            return
        if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
            if required:
                raise ValueError(
                    f"Required corresponding source file must be a regular non-symlink file: {src}"
                )
            return
        if st.st_nlink > 1:
            if required:
                raise ValueError(
                    f"Refusing hardlinked required source file (st_nlink={st.st_nlink} > 1): {src}"
                )
            return
        if resolved_output is not None and src.resolve() == resolved_output:
            if required:
                raise ValueError(f"Output path cannot overwrite required source file: {src}")
            return
        rel = PurePosixPath(arc)
        if _is_forbidden(rel):
            return
        collected[arc] = src

    for req_rel in ALLOWED_REQUIRED_FILES:
        candidate = resolved_root / req_rel
        if not candidate.exists() and not candidate.is_symlink():
            raise FileNotFoundError(f"Missing required corresponding source file: {candidate}")
        _add_file(candidate, req_rel, required=True)

    for opt_rel in ALLOWED_OPTIONAL_FILES:
        candidate = resolved_root / opt_rel
        if candidate.exists() or candidate.is_symlink():
            _add_file(candidate, opt_rel, required=False)

    def _walk_allowed_dir(base_dir: Path) -> None:
        for current, dirnames, filenames in os.walk(base_dir, topdown=True, followlinks=False):
            current_path = Path(current)
            rel_dir = current_path.relative_to(resolved_root)
            # Prune excluded directories and symlinks in-place
            kept_dirs: list[str] = []
            for dname in sorted(dirnames):
                sub_path = current_path / dname
                if sub_path.is_symlink():
                    continue
                sub_rel = PurePosixPath(*(rel_dir.parts + (dname,)))
                if _is_forbidden(sub_rel):
                    continue
                kept_dirs.append(dname)
            dirnames[:] = kept_dirs

            for fname in sorted(filenames):
                file_path = current_path / fname
                arc = PurePosixPath(*(rel_dir.parts + (fname,))).as_posix()
                _add_file(file_path, arc, required=False)

    for dir_rel in ALLOWED_DIRS:
        base_dir = resolved_root / dir_rel
        if not base_dir.is_dir() or base_dir.is_symlink():
            raise FileNotFoundError(f"Missing required corresponding source directory: {base_dir}")
        _walk_allowed_dir(base_dir)

    for dir_rel in ALLOWED_OPTIONAL_DIRS:
        base_dir = resolved_root / dir_rel
        if base_dir.is_symlink() or not base_dir.is_dir():
            if require_extension and dir_rel == "extension":
                raise FileNotFoundError(f"Missing required extension source directory: {base_dir}")
            continue
        _walk_allowed_dir(base_dir)

    return [(collected[arc], arc) for arc in sorted(collected)]


def build_source_archive(
    root: Path,
    output_path: Path,
    *,
    require_extension: bool = False,
) -> list[str]:
    """Build deterministic gzip tarball at `output_path` and return archived member paths."""
    resolved_root = root.resolve()
    resolved_output = output_path.resolve()
    if require_extension:
        entries = collect_allowlisted_files(resolved_root, resolved_output, require_extension=True)
    else:
        entries = collect_allowlisted_files(resolved_root, resolved_output)

    resolved_output.parent.mkdir(parents=True, exist_ok=True)
    tmp_output = resolved_output.with_name(f".{resolved_output.name}.tmp.{os.getpid()}")
    mtime = int(os.environ.get("SOURCE_DATE_EPOCH", "0"))
    open_flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)

    try:
        with tarfile.open(tmp_output, mode="w:gz", compresslevel=6, format=tarfile.PAX_FORMAT) as tf:
            for src_path, arcname in entries:
                fd = os.open(src_path, open_flags)
                with os.fdopen(fd, "rb") as fh:
                    st = os.fstat(fh.fileno())
                    if not stat.S_ISREG(st.st_mode) or st.st_nlink > 1:
                        raise ValueError(
                            f"Refusing unsafe or hardlinked source file at read time (st_nlink={st.st_nlink}): {src_path}"
                        )
                    info = tarfile.TarInfo(name=arcname)
                    info.size = st.st_size
                    info.mode = 0o755 if (st.st_mode & 0o111) else 0o644
                    info.uid = 0
                    info.gid = 0
                    info.uname = "root"
                    info.gname = "root"
                    info.mtime = mtime
                    tf.addfile(info, fh)
        os.chmod(tmp_output, 0o644)
        os.replace(tmp_output, resolved_output)
    finally:
        if tmp_output.exists():
            tmp_output.unlink(missing_ok=True)

    return [arc for _, arc in entries]


def main() -> int:
    default_root = Path(__file__).resolve().parent.parent
    parser = argparse.ArgumentParser(description="Package Gemini Hub corresponding source archive.")
    parser.add_argument("--root", type=Path, default=default_root, help="Source root directory.")
    parser.add_argument(
        "--output",
        type=Path,
        default=default_root / "dist" / "gemini-hub-source.tar.gz",
        help="Output .tar.gz path.",
    )
    parser.add_argument(
        "--require-extension",
        action="store_true",
        help="Fail if the extension/ directory is missing or invalid.",
    )
    args = parser.parse_args()

    archived = build_source_archive(args.root, args.output, require_extension=args.require_extension)
    print(f"[ok] Packaged {len(archived)} allowlisted source files into {args.output}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
