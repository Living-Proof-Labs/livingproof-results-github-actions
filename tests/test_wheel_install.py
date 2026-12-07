# SPDX-License-Identifier: Apache-2.0
import os
import subprocess
import sys
from importlib.metadata import entry_points
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def test_entry_point_registered():
    eps = [
        ep
        for ep in entry_points(group="livingproof.capability.commands")
        if ep.name == "results-github-actions"
    ]
    assert len(eps) == 1
    assert eps[0].value == "livingproof_results_github_actions.cli:results_github_actions"


def test_clean_wheel_install_and_help(tmp_path):
    dist_dir = tmp_path / "dist"
    subprocess.run(
        [sys.executable, "-m", "build", "--wheel", "--no-isolation", "--outdir", str(dist_dir)],
        cwd=ROOT,
        check=True,
    )
    (wheel,) = dist_dir.glob("livingproof_results_github_actions-*.whl")

    venv_dir = tmp_path / "venv"
    subprocess.run(["uv", "venv", "--python", sys.executable, str(venv_dir)], check=True)
    bin_dir = venv_dir / ("Scripts" if os.name == "nt" else "bin")
    python = bin_dir / "python"
    cli_bin = bin_dir / "livingproof-results-github-actions"

    subprocess.run(
        ["uv", "pip", "install", "--python", str(python), "--no-cache", str(wheel)],
        check=True,
    )

    help_res = subprocess.run([str(cli_bin), "--help"], capture_output=True, text=True, check=True)
    assert "load" in help_res.stdout

    load_help = subprocess.run(
        [str(cli_bin), "load", "--help"], capture_output=True, text=True, check=True
    )
    assert "--output" in load_help.stdout
