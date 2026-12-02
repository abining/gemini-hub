#!/usr/bin/env python3
"""Create a deterministic, strictly allowlisted MV3 browser extension ZIP archive."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from hub.extension_archive import build_extension_zip  # noqa: E402


def main() -> int:
    parser = argparse.ArgumentParser(description="Package Gemini Hub MV3 browser extension ZIP.")
    parser.add_argument(
        "--root",
        type=Path,
        default=_REPO_ROOT / "extension",
        help="Extension source directory.",
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=_REPO_ROOT / "dist" / "gemini-hub-extension.zip",
        help="Output .zip path.",
    )
    args = parser.parse_args()

    archived = build_extension_zip(args.root, args.output)
    print(f"[ok] Packaged {len(archived)} allowlisted extension files into {args.output}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
