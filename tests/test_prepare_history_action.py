# SPDX-License-Identifier: Apache-2.0
"""Verify prepare-history/action.yml stays a thin locked wrapper."""

import os
import re
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
ACTION = ROOT / "prepare-history" / "action.yml"


def _action_text() -> str:
    return ACTION.read_text(encoding="utf-8")


def _prepare_script(text: str) -> str:
    lines = text.splitlines()
    start = next(index for index, line in enumerate(lines) if line.strip() == "id: prepare")
    run_at = next(index for index in range(start, len(lines)) if lines[index].strip() == "run: |")
    body_indent = len(lines[run_at]) - len(lines[run_at].lstrip(" ")) + 2
    body: list[str] = []
    for line in lines[run_at + 1 :]:
        if line.strip() and not line.startswith(" " * body_indent):
            break
        body.append(line[body_indent:] if line.startswith(" " * body_indent) else "")
    return "\n".join(body)


def _stub_uv(bindir: Path, log: Path) -> None:
    path = bindir / "uv"
    path.write_text(
        "#!/bin/sh\n"
        f'printf "ENV=%s\\n" "$UV_PROJECT_ENVIRONMENT" >> {str(log)!r}\n'
        f'printf "ARGS=%s\\n" "$*" >> {str(log)!r}\n',
        encoding="utf-8",
    )
    path.chmod(0o755)


def _run_prepare(
    tmp_path: Path,
    extra_env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    log = tmp_path / "uv.log"
    bindir = tmp_path / "bin"
    bindir.mkdir()
    _stub_uv(bindir, log)
    (tmp_path / "runner").mkdir()
    env = os.environ.copy()
    env.update(
        {
            "PATH": f"{bindir}{os.pathsep}{env.get('PATH', '')}",
            "GITHUB_ACTION_PATH": str(ACTION.parent),
            "GITHUB_OUTPUT": str(tmp_path / "github-output"),
            "RUNNER_TEMP": str(tmp_path / "runner"),
            "GH_TOKEN": "tok-value",
            "INPUT_OUTPUT": str(tmp_path / "out"),
            "INPUT_REPO": "Living-Proof-Labs/demo",
            "INPUT_FALLBACK_RESULTS": "",
            "INPUT_CURRENT_RESULTS": "",
            "INPUT_HISTORY_WORKFLOW": "verify-and-report.yml",
            "INPUT_RESULTS_PREFIX": "livingproof-results-",
            "INPUT_LIMIT": "20",
            "INPUT_REVISION_WORKFLOW": "",
            "INPUT_REVISION_EVENTS": "workflow_dispatch",
            "INPUT_PAIRED_ARTIFACT_PREFIX": "",
        }
    )
    if extra_env:
        env.update(extra_env)
    proc = subprocess.run(
        ["bash", "-c", _prepare_script(_action_text())],
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )
    proc.command_log = log.read_text(encoding="utf-8") if log.exists() else ""  # type: ignore[attr-defined]
    return proc


def test_prepare_history_action_uses_isolated_frozen_lock(tmp_path):
    proc = _run_prepare(tmp_path)
    assert proc.returncode == 0, proc.stderr
    log = proc.command_log  # type: ignore[attr-defined]
    expected_venv = tmp_path / "runner" / "livingproof-results-github-actions-history-venv"
    assert f"ENV={expected_venv}" in log
    assert f"ARGS=run --frozen --no-dev --project {ACTION.parent}/.. --" in log
    assert "livingproof-results-github-actions prepare-history" in log
    assert "--repo=Living-Proof-Labs/demo" in log
    assert "--github-output=" in log
    assert "--current-results" not in log
    assert "--fallback-results" not in log
    assert "--revision-workflow" not in log
    assert "--paired-artifact-prefix" not in log


def test_prepare_history_action_forwards_optional_flags(tmp_path):
    proc = _run_prepare(
        tmp_path,
        {
            "INPUT_FALLBACK_RESULTS": "fb",
            "INPUT_CURRENT_RESULTS": "curr",
            "INPUT_REVISION_WORKFLOW": ".github/workflows/revision.yml",
            "INPUT_REVISION_EVENTS": "workflow_dispatch, push",
            "INPUT_PAIRED_ARTIFACT_PREFIX": "paired-",
        },
    )
    assert proc.returncode == 0, proc.stderr
    log = proc.command_log  # type: ignore[attr-defined]
    assert "--fallback-results=fb" in log
    assert "--current-results=curr" in log
    assert "--revision-workflow=.github/workflows/revision.yml" in log
    assert "--revision-event=workflow_dispatch --revision-event=push" in log
    assert "--paired-artifact-prefix=paired-" in log


def test_prepare_history_action_parses_multiline_revision_events(tmp_path):
    proc = _run_prepare(
        tmp_path,
        {
            "INPUT_REVISION_WORKFLOW": ".github/workflows/revision.yml",
            "INPUT_REVISION_EVENTS": "workflow_dispatch\n  push,\n\tschedule\n",
        },
    )
    assert proc.returncode == 0, proc.stderr
    log = proc.command_log  # type: ignore[attr-defined]
    assert (
        "--revision-event=workflow_dispatch --revision-event=push --revision-event=schedule" in log
    )


def test_prepare_history_action_ignores_blank_revision_events(tmp_path):
    proc = _run_prepare(
        tmp_path,
        {
            "INPUT_REVISION_WORKFLOW": ".github/workflows/revision.yml",
            "INPUT_REVISION_EVENTS": "  , \n\t ",
        },
    )
    assert proc.returncode == 0, proc.stderr
    log = proc.command_log  # type: ignore[attr-defined]
    assert "--revision-workflow=.github/workflows/revision.yml" in log
    assert "--revision-event" not in log


def test_prepare_history_action_pins_upload_and_never_interpolates_token():
    text = _action_text()
    script = _prepare_script(text)
    assert "inputs.github-token" not in script
    assert "GH_TOKEN" not in script
    assert "uses: actions/upload-artifact@ea165f8d65b6e75b540449e92b4886f43607fa02 # v4.6.2" in text
    assert re.search(r"(?m)^        include-hidden-files: true$", text)
    assert re.search(r"(?m)^        if-no-files-found: error$", text)
    outputs_block = text.split("\noutputs:", 1)[1].split("\nruns:", 1)[0]
    for out in ("runs:", "source:", "overlaid:"):
        assert f"  {out}" in outputs_block
