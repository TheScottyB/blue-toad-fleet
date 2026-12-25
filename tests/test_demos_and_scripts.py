"""Smoke tests for demo/ runners and scripts/ syntax + clean module import."""

from __future__ import annotations

import importlib
import py_compile
import shutil
import subprocess
from pathlib import Path

import pytest


ROOT = Path(__file__).resolve().parent.parent


def test_demo_run_demo_executes_cleanly(capsys):
    from demo import run_demo

    assert run_demo.main() == 0
    out = capsys.readouterr().out
    assert "BLUE TOAD FLEET" in out
    assert "SHEET" in out


def test_demo_run_cycles_executes_cleanly(capsys):
    from demo import run_cycles

    assert run_cycles.main() == 0
    out = capsys.readouterr().out
    assert "CYCLE 1" in out
    assert "CYCLE 2" in out
    assert "RESULT" in out


def test_demo_build_console_renders_to_temp_dir(monkeypatch, tmp_path, capsys):
    from demo import build_console

    monkeypatch.setattr(build_console, "OUT", tmp_path)
    assert build_console.main() == 0
    rendered = tmp_path / "console.html"
    assert rendered.is_file()
    html = rendered.read_text(encoding="utf-8")
    assert "Blue Toad" in html or "BLUE TOAD" in html
    assert "wrote" in capsys.readouterr().out


def test_all_python_scripts_compile_and_import_cleanly():
    script_paths = sorted((ROOT / "scripts").glob("*.py"))
    assert len(script_paths) >= 18
    for path in script_paths:
        py_compile.compile(str(path), doraise=True)
        mod = importlib.import_module(f"scripts.{path.stem}")
        assert mod is not None


def test_capture_screenshots_mjs_passes_node_syntax_check():
    node = shutil.which("node")
    if node is None:
        pytest.skip("node not installed")
    target = ROOT / "scripts" / "capture_screenshots.mjs"
    proc = subprocess.run([node, "--check", str(target)], capture_output=True, text=True)
    assert proc.returncode == 0, proc.stderr or proc.stdout
