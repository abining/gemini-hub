"""Pytest wrapper that runs Node syntax & unit tests for `web/assets/*.js`."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent.parent


def test_node_js_syntax_and_unit_suite():
    node_bin = shutil.which("node")
    assert node_bin is not None, "Node.js runtime is required for web JS tests"

    for js_path in sorted((REPO_ROOT / "web" / "assets").glob("*.js")):
        res = subprocess.run([node_bin, "--check", str(js_path)], capture_output=True, text=True)
        assert res.returncode == 0, f"Syntax check failed for {js_path}: {res.stderr}"

    unit_res = subprocess.run(
        [node_bin, "--test", str(REPO_ROOT / "tests" / "web" / "test_frontend_js.mjs")],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
    )
    assert unit_res.returncode == 0, f"Node unit tests failed:\n{unit_res.stdout}\n{unit_res.stderr}"
