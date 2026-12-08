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
    path.write_text(
        f"#!/bin/sh\nprintf '%s\\n' \"{name} $*\" >> {str(log)!r}\n",
        encoding="utf-8",
    )
    path.chmod(0o755)


def _run_stage(
    tmp_path: Path, *, package_source: str, run_id: str = ""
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
