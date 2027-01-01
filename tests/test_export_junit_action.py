# SPDX-License-Identifier: Apache-2.0
"""Verify export-junit/action.yml stays a thin locked wrapper."""

import os
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
ACTION = ROOT / "export-junit" / "action.yml"


def _action_text() -> str:
    return ACTION.read_text(encoding="utf-8")


def _export_script(text: str) -> str:
    lines = text.splitlines()
    start = next(index for index, line in enumerate(lines) if line.strip() == "id: export")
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


def _run_export(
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
            "GITHUB_STEP_SUMMARY": str(tmp_path / "summary.md"),
            "RUNNER_TEMP": str(tmp_path / "runner"),
            "INPUT_RESULTS_DIR": str(tmp_path / "results"),
            "INPUT_RUNS_DIR": "",
            "INPUT_RUNS": "",
            "INPUT_PLANNED": "",
            "INPUT_OUTPUT": str(tmp_path / "scenarios.xml"),
            "INPUT_SUITE_NAME": "livingproof-scenarios",
            "INPUT_REPORT_BASE_URL": "",
            "INPUT_UPLOAD_ARTIFACT": "true",
            "INPUT_ARTIFACT_NAME": "livingproof-scenario-junit-1-1",
            "INPUT_DEFAULT_ARTIFACT_NAME": "livingproof-scenario-junit-99-2",
            "INPUT_WRITE_SUMMARY": "true",
        }
    )
    if extra_env:
        env.update(extra_env)
    proc = subprocess.run(
        ["bash", "-c", _export_script(_action_text())],
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )
    proc.command_log = log.read_text(encoding="utf-8") if log.exists() else ""  # type: ignore[attr-defined]
    return proc


def test_export_junit_action_uses_isolated_frozen_lock(tmp_path):
    proc = _run_export(tmp_path)
    assert proc.returncode == 0, proc.stderr
    log = proc.command_log  # type: ignore[attr-defined]
    expected_venv = tmp_path / "runner" / "livingproof-results-github-actions-junit-venv"
    assert f"ENV={expected_venv}" in log
    assert f"ARGS=run --frozen --no-dev --project {ACTION.parent}/.. --" in log
    assert "livingproof-results-github-actions export-junit" in log
    assert f"--results-dir={tmp_path / 'results'}" in log
    assert f"--out={tmp_path / 'scenarios.xml'}" in log
    assert "--suite-name=livingproof-scenarios" in log
    assert "--artifact-name=livingproof-scenario-junit-1-1" in log
    assert f"--summary-file={tmp_path / 'summary.md'}" in log
    assert "--github-output=" in log
    assert "--runs-dir" not in log
    assert "--planned" not in log
    assert "--report-base-url" not in log
    gh_out = (tmp_path / "github-output").read_text(encoding="utf-8")
    assert "artifact-name=livingproof-scenario-junit-1-1" in gh_out


def test_export_junit_action_forwards_optional_flags_and_spaces_in_run_paths(tmp_path):
    proc = _run_export(
        tmp_path,
        {
            "INPUT_RESULTS_DIR": "",
            "INPUT_RUNS_DIR": "runs-dir",
            "INPUT_RUNS": "run a\n  run-b\r\n\n  run c  ",
            "INPUT_PLANNED": "planned.json",
            "INPUT_REPORT_BASE_URL": "https://example.com/reports/",
            "INPUT_WRITE_SUMMARY": "false",
            "INPUT_UPLOAD_ARTIFACT": "false",
            "INPUT_ARTIFACT_NAME": "",
        },
    )
    assert proc.returncode == 0, proc.stderr
    log = proc.command_log  # type: ignore[attr-defined]
    assert "--results-dir" not in log
    assert "--runs-dir=runs-dir" in log
    assert "--run=run a --run=run-b --run=run c" in log
    assert "--planned=planned.json" in log
    assert "--report-base-url=https://example.com/reports/" in log
    assert "--summary-file" not in log
    assert "--artifact-name" not in log
    gh_out = (tmp_path / "github-output").read_text(encoding="utf-8")
    assert "artifact-name=\n" in gh_out


def test_export_junit_action_trims_whitespace_only_artifact_name(tmp_path):
    proc = _run_export(tmp_path, {"INPUT_ARTIFACT_NAME": "   \t  "})
    assert proc.returncode == 0, proc.stderr
    log = proc.command_log  # type: ignore[attr-defined]
    assert "--artifact-name=livingproof-scenario-junit-99-2" in log
    gh_out = (tmp_path / "github-output").read_text(encoding="utf-8")
    assert "artifact-name=livingproof-scenario-junit-99-2" in gh_out


def test_export_junit_action_is_non_blocking_and_keeps_default_retention():
    text = _action_text()
    assert "dorny/test-reporter@14de1c42f731ff496d1e7aab59552145f4d84f13" in text
    assert "use-actions-summary: 'false'" in text
    assert "fail-on-error: false" in text
    assert "fail-on-empty: true" in text
    assert "steps.report.outputs.url_html" in text
    assert "steps.export.outputs.exists == 'true'" in text
    assert "!cancelled() && inputs.upload-artifact == 'true'" in text
    assert "hashFiles(" not in text
    assert "retention-days:" not in text
    assert "actions/upload-artifact@ea165f8d65b6e75b540449e92b4886f43607fa02" in text
    assert "pull-requests:" not in text
