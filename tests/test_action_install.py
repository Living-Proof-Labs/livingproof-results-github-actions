# SPDX-License-Identifier: Apache-2.0
"""The composite action installs from its own lock unless package-source is set."""

import os
import re
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
ACTION = ROOT / "action.yml"
README = ROOT / "README.md"


def _action_text() -> str:
    return ACTION.read_text(encoding="utf-8")


def _input_block(text: str, name: str) -> str:
    lines = text.splitlines()
    header = f"  {name}:"
    start = next(index for index, line in enumerate(lines) if line.startswith(header))
    body = [lines[start]]
    for line in lines[start + 1 :]:
        if line.strip() and (len(line) - len(line.lstrip(" "))) < 4:
            break
        body.append(line)
    return "\n".join(body)


def _stage_script(text: str) -> str:
    lines = text.splitlines()
    start = next(index for index, line in enumerate(lines) if line.strip() == "id: stage")
    run_at = next(index for index in range(start, len(lines)) if lines[index].strip() == "run: |")
    body_indent = len(lines[run_at]) - len(lines[run_at].lstrip(" ")) + 2
    body: list[str] = []
    for line in lines[run_at + 1 :]:
        if line.strip() and not line.startswith(" " * body_indent):
            break
        body.append(line[body_indent:] if line.startswith(" " * body_indent) else "")
    script = "\n".join(body)
    assert script.strip(), "stage step has no run script"
    return script


def _stub(directory: Path, name: str, log: Path) -> None:
    path = directory / name
    quoted_log = str(log)
    if name == "uv":
        script = (
            "#!/bin/sh\n"
            "printf '%s\\n' "
            '"uv UV_PROJECT_ENVIRONMENT=${UV_PROJECT_ENVIRONMENT-} '
            f'VIRTUAL_ENV=${{VIRTUAL_ENV-}}" >> {quoted_log!r}\n'
            f"printf '%s\\n' \"uv $*\" >> {quoted_log!r}\n"
        )
    else:
        script = f"#!/bin/sh\nprintf '%s\\n' \"{name} $*\" >> {quoted_log!r}\n"
    path.write_text(script, encoding="utf-8")
    path.chmod(0o755)


def _run_stage(
    tmp_path: Path,
    *,
    package_source: str,
    run_id: str = "",
    caller_env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    log = tmp_path / "commands.log"
    bindir = tmp_path / "bin"
    bindir.mkdir()
    _stub(bindir, "uv", log)
    _stub(bindir, "uvx", log)
    output = tmp_path / "github-output"
    env = os.environ.copy()
    env.update(
        {
            "PATH": f"{bindir}{os.pathsep}{env.get('PATH', '')}",
            "INPUT_SOURCE": "fixtures/local",
            "INPUT_STAGE_DIR": str(tmp_path / "stage"),
            "INPUT_RUN_ID": run_id,
            "INPUT_PACKAGE_SOURCE": package_source,
            "GITHUB_ACTION_PATH": str(ROOT),
            "GITHUB_OUTPUT": str(output),
            "RUNNER_TEMP": str(tmp_path / "runner"),
            "LOG": str(log),
        }
    )
    if caller_env:
        env.update(caller_env)
    (tmp_path / "runner").mkdir()
    result = subprocess.run(
        ["bash", "-c", _stage_script(_action_text())],
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )
    result.command_log = log.read_text(encoding="utf-8") if log.exists() else ""  # type: ignore[attr-defined]
    return result


def test_default_install_uses_the_action_lock(tmp_path):
    """An empty package-source runs the checkout with its lock, not uvx."""
    result = _run_stage(tmp_path, package_source="")
    assert result.returncode == 0, result.stderr
    log = result.command_log  # type: ignore[attr-defined]
    assert f"uv run --frozen --no-dev --project {ROOT} --" in log
    assert "livingproof-results-github-actions stage" in log
    assert "--source fixtures/local" in log
    assert "uvx " not in log
    assert "::warning::" not in result.stdout


def test_default_install_does_not_reuse_the_caller_venv(tmp_path):
    """A caller .venv is not the environment uv syncs."""
    caller_venv = tmp_path / "workspace" / ".venv"
    result = _run_stage(
        tmp_path,
        package_source="",
        caller_env={
            "UV_PROJECT_ENVIRONMENT": str(caller_venv),
            "VIRTUAL_ENV": str(caller_venv),
        },
    )
    assert result.returncode == 0, result.stderr
    log = result.command_log  # type: ignore[attr-defined]
    runner_venv = tmp_path / "runner" / "livingproof-results-github-actions-venv"
    assert f"UV_PROJECT_ENVIRONMENT={runner_venv}" in log
    assert f"UV_PROJECT_ENVIRONMENT={caller_venv}" not in log
    assert f"VIRTUAL_ENV={caller_venv}" in log


def test_uvx_from_is_not_unconditional():
    """uvx --from exists only on the package-source branch."""
    script = _stage_script(_action_text())
    marker = 'if [ -n "$INPUT_PACKAGE_SOURCE" ]; then'
    assert marker in script
    before, _, _after = script.partition(marker)
    assert "uvx --from" not in before
    assert "uvx --from" in script


def test_package_source_is_optional_and_deprecated():
    block = _input_block(_action_text(), "package-source")
    assert re.search(r"(?m)^    required: false$", block)
    assert re.search(r"(?m)^    default: ''$", block)
    assert "deprecated" in block.lower()


def test_package_source_override_warns(tmp_path):
    result = _run_stage(tmp_path, package_source="livingproof-results-github-actions")
    assert result.returncode == 0, result.stderr
    assert "::warning::" in result.stdout
    assert "deprecated" in result.stdout.lower()
    log = result.command_log  # type: ignore[attr-defined]
    assert "uvx --from livingproof-results-github-actions" in log
    assert "uv run " not in log


def test_readme_says_package_source_is_deprecated():
    text = README.read_text(encoding="utf-8").lower()
    assert "package-source" in text
    assert "deprecated" in text
    assert "later release" in text


def test_artifact_name_defaults_to_the_run_uuid_name_not_workflow_ids():
    text = _action_text()
    block = _input_block(text, "artifact-name")
    assert re.search(r"(?m)^    default: ''$", block)
    assert "r1" in block
    assert "github.run_id" not in text.split("runs:", 1)[0]
    assert "github.run_attempt" not in text


def test_upload_uses_the_resolved_name_and_never_overwrites():
    text = _action_text()
    upload = text.split("id: upload", 1)[1]
    assert "name: " + "$" + "{{ steps.stage.outputs.artifact-name }}" in upload
    assert re.search(r"(?m)^        overwrite: false$", upload)
    assert "value: " + "$" + "{{ steps.stage.outputs.artifact-name }}" in text


def test_stage_receives_the_name_override_and_the_step_output_file(tmp_path):
    result = _run_stage(
        tmp_path, package_source="", caller_env={"INPUT_ARTIFACT_NAME": "livingproof-results-5-1"}
    )
    assert result.returncode == 0, result.stderr
    log = result.command_log  # type: ignore[attr-defined]
    assert "--artifact-name livingproof-results-5-1" in log
    assert f"--github-output {tmp_path / 'github-output'}" in log


def test_stage_without_a_name_override_asks_the_package_to_name_the_archive(tmp_path):
    result = _run_stage(tmp_path, package_source="")
    assert result.returncode == 0, result.stderr
    log = result.command_log  # type: ignore[attr-defined]
    assert "--artifact-name" not in log
    assert "--github-output" in log


def test_legacy_package_stage_gets_only_preexisting_flags(tmp_path):
    r = _run_stage(
        tmp_path,
        package_source="livingproof-results-github-actions==3.0.0",
        run_id="0193a8f0-0000-7000-8000-000000000001",
        caller_env={"GITHUB_RUN_ID": "42", "GITHUB_RUN_ATTEMPT": "3"},
    )
    assert r.returncode == 0, r.stderr
    command = r.command_log  # type: ignore[attr-defined]
    assert "--run-id 0193a8f0-0000-7000-8000-000000000001" in command
    assert "--artifact-name" not in command
    assert "--github-output" not in command
    assert (
        "artifact-name=livingproof-results-42-3"
        in (tmp_path / "github-output").read_text().splitlines()
    )


def test_default_stage_allocates_an_invocation_local_directory(tmp_path):
    result = _run_stage(tmp_path, package_source="", caller_env={"INPUT_STAGE_DIR": ""})
    assert result.returncode == 0, result.stderr
    entry = (tmp_path / "github-output").read_text().strip()
    assert entry.startswith(f"stage-dir={tmp_path}/runner/livingproof-results-stage.")
    assert Path(entry.removeprefix("stage-dir=")).is_dir()
