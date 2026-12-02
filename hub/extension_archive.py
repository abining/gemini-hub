"""Deterministic, strictly allowlisted ZIP packaging for the MV3 browser extension."""

from __future__ import annotations

import io
import os
import stat
import zipfile
from pathlib import Path, PurePosixPath

ARCHIVE_ROOT_DIR = "gemini-hub-extension"

ALLOWED_EXTENSION_FILES: tuple[str, ...] = (
    "LICENSE",
    "NOTICE.txt",
    "README.md",
    "_locales/en/messages.json",
    "_locales/zh_CN/messages.json",
    "manifest.json",
    "popup.html",
    "popup.js",
    "安装说明.txt",
)


def _ensure_safe_dir_chain(root: Path, rel_path: PurePosixPath) -> Path:
    """Resolve `rel_path` inside `root` without traversing symlinks."""
    if rel_path.is_absolute() or ".." in rel_path.parts:
        raise ValueError(f"Unsafe extension archive path: {rel_path}")
    current = root
    for part in rel_path.parts[:-1]:
        current = current / part
        try:
            st = current.lstat()
        except OSError as exc:
            raise FileNotFoundError(f"Missing extension directory component: {current}") from exc
        if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
            raise ValueError(f"Extension directory component must not be a symlink: {current}")
    target = current / rel_path.parts[-1]
    return target


def collect_extension_entries(extension_dir: Path) -> list[tuple[Path, str]]:
    """Verify and return sorted `(source_path, rel_posix_path)` pairs for allowlisted files."""
    if extension_dir.is_symlink() or not extension_dir.is_dir():
        raise FileNotFoundError(f"Extension directory not found: {extension_dir}")
    resolved_root = extension_dir.resolve()
    entries: list[tuple[Path, str]] = []

    for rel_str in sorted(ALLOWED_EXTENSION_FILES):
        rel = PurePosixPath(rel_str)
        src = _ensure_safe_dir_chain(resolved_root, rel)
        try:
            st = src.lstat()
        except OSError as exc:
            raise FileNotFoundError(f"Missing required extension file: {src}") from exc
        if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
            raise ValueError(f"Extension file must be a regular non-symlink file: {src}")
        if st.st_nlink > 1:
            raise ValueError(
                f"Refusing hardlinked extension file (st_nlink={st.st_nlink} > 1): {src}"
            )
        entries.append((src, rel.as_posix()))

    return entries


def list_extension_files(extension_dir: Path) -> list[str]:
    """Return sorted relative POSIX paths for all verified allowlisted extension files."""
    return [rel for _, rel in collect_extension_entries(extension_dir)]


def build_extension_zip_bytes(extension_dir: Path) -> bytes:
    """Build deterministic ZIP archive bytes containing only allowlisted extension members."""
    entries = collect_extension_entries(extension_dir)
    open_flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    buf = io.BytesIO()

    with zipfile.ZipFile(buf, mode="w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
        for src_path, rel_posix in entries:
            fd = os.open(src_path, open_flags)
            with os.fdopen(fd, "rb") as fh:
                st = os.fstat(fh.fileno())
                if not stat.S_ISREG(st.st_mode) or st.st_nlink > 1:
                    raise ValueError(
                        f"Refusing unsafe or hardlinked extension file at read time (st_nlink={st.st_nlink}): {src_path}"
                    )
                payload = fh.read()

            info = zipfile.ZipInfo(
                filename=f"{ARCHIVE_ROOT_DIR}/{rel_posix}",
                date_time=(1980, 1, 1, 0, 0, 0),
            )
            info.compress_type = zipfile.ZIP_DEFLATED
            info.external_attr = 0o644 << 16
            zf.writestr(info, payload)

    return buf.getvalue()


def build_extension_zip(extension_dir: Path, output_path: Path) -> list[str]:
    """Write deterministic allowlisted extension ZIP to `output_path` atomically."""
    resolved_output = output_path.resolve()
    entries = collect_extension_entries(extension_dir)
    for src_path, _ in entries:
        if src_path.resolve() == resolved_output:
            raise ValueError(f"Output path cannot overwrite extension source file: {src_path}")

    zip_bytes = build_extension_zip_bytes(extension_dir)
    resolved_output.parent.mkdir(parents=True, exist_ok=True)
    tmp_output = resolved_output.with_name(f".{resolved_output.name}.tmp.{os.getpid()}")
    try:
        fd = os.open(str(tmp_output), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o644)
        with os.fdopen(fd, "wb") as fh:
            fh.write(zip_bytes)
        os.chmod(tmp_output, 0o644)
        os.replace(tmp_output, resolved_output)
    finally:
        if tmp_output.exists():
            tmp_output.unlink(missing_ok=True)

    return [f"{ARCHIVE_ROOT_DIR}/{rel}" for _, rel in entries]
