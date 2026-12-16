# SPDX-License-Identifier: Apache-2.0
"""The fixture-load job must query the workflow that owns the uploaded artifact."""

import re
import subprocess

from conftest import ROOT

_VERIFY_WORKFLOW = ROOT / ".github" / "workflows" / "verify.yml"
_REPOSITORY = "Living-Proof-Labs/livingproof-results-github-actions"
_WORKFLOW_DIR = f"{_REPOSITORY}/.github/workflows"
_HARD_CODED_VERIFY = re.compile(r"--workflow(?:=|\s+)verify\.yml\b")
_WORKFLOW_FLAG = '--workflow "$WORKFLOW_FILE"'

# github.workflow_ref is "<owner>/<repo>/.github/workflows/<file>@<ref>".
# A called workflow names the caller, so a push to main is release.yml.
_RUNNING_WORKFLOW = {
    f"{_WORKFLOW_DIR}/release.yml@refs/heads/main": "release.yml",
    f"{_WORKFLOW_DIR}/verify.yml@refs/pull/12/merge": "verify.yml",
    f"{_WORKFLOW_DIR}/verify.yml@refs/heads/gh-readonly-queue/main/pr-12-abc": "verify.yml",
}


def _job(workflow_text: str, name: str) -> str:
    """Return one job body, from its key through the line before the next job."""
    lines = workflow_text.splitlines(keepends=True)
    header = f"  {name}:"
    start = next((i for i, line in enumerate(lines) if line.startswith(header)), None)
    if start is None:
        raise AssertionError(f"Job {name!r} is missing from verify.yml")
    end = start + 1
    while end < len(lines) and not re.match(r"^  [A-Za-z0-9_-]+:\s*(?:#.*)?$", lines[end]):
        end += 1
    return "".join(lines[start:end])


def _fixture_load_script(job: str) -> str:
    """Return the folded run script that lists and loads the fixture artifact."""
    lines = job.splitlines()
    scripts: list[str] = []
    index = 0
    while index < len(lines):
        if lines[index].strip() != "run: |":
            index += 1
            continue
        body_indent = len(lines[index]) - len(lines[index].lstrip(" ")) + 2
        index += 1
        body: list[str] = []
        while index < len(lines):
            line = lines[index]
            if line.strip() and not line.startswith(" " * body_indent):
                break
            body.append(line[body_indent:] if line.startswith(" " * body_indent) else "")
            index += 1
        scripts.append("\n".join(body))
    matches = [script for script in scripts if "livingproof-results-github-actions list" in script]
    if len(matches) != 1:
        raise AssertionError(
            f"verify-fixture-load must contain one list/load script, found {len(matches)}"
        )
    return matches[0]


def _invocations(script: str) -> list[tuple[str, str]]:
    """Return ``(subcommand, line)`` for each list or load command, in order."""
    found = []
    for line in script.splitlines():
        match = re.search(r"livingproof-results-github-actions\s+(list|load)\b", line)
        if match:
            found.append((match.group(1), line))
    return found


def _derived_workflow_file(script: str, workflow_ref: str) -> str:
    """Evaluate the script's own ``WORKFLOW_FILE`` assignments against ``workflow_ref``."""
    assignments = [
        line.strip() for line in script.splitlines() if line.strip().startswith("WORKFLOW_FILE=")
    ]
    if not assignments or not any("WORKFLOW_REF" in line for line in assignments):
        raise AssertionError("WORKFLOW_FILE is not derived from WORKFLOW_REF")
    if any("$(" in line or "`" in line for line in assignments):
        raise AssertionError("WORKFLOW_FILE derivation must be a parameter expansion")
    completed = subprocess.run(
        ["bash", "-c", "\n".join(assignments) + '\nprintf "%s" "$WORKFLOW_FILE"'],
        check=True,
        capture_output=True,
        text=True,
        env={"WORKFLOW_REF": workflow_ref, "PATH": "/usr/bin:/bin"},
    )
    return completed.stdout


def test_verify_fixture_load_uses_the_running_workflow_file():
    """list and load follow ``github.workflow_ref`` instead of a hard-coded verify.yml.

    On a push to main, verify.yml is called from release.yml and the fixture artifact
    is uploaded to that Release run. Looking up verify.yml finds nothing.
    """
    job = _job(_VERIFY_WORKFLOW.read_text(encoding="utf-8"), "verify-fixture-load")
    script = _fixture_load_script(job)
    problems: list[str] = []

    if "WORKFLOW_REF: ${{ github.workflow_ref }}" not in job:
        problems.append("workflow file is not derived from github.workflow_ref")
    if "${{ github.workflow_ref }}" in script:
        problems.append(
            "github.workflow_ref is interpolated in the script instead of the environment"
        )

    invocations = _invocations(script)
    if [name for name, _line in invocations] != ["list", "load"]:
        problems.append(f"expected list and load commands, found {invocations!r}")
    for name, line in invocations:
        if _HARD_CODED_VERIFY.search(line):
            problems.append(f"{name} passes a hard-coded --workflow verify.yml")
        if _WORKFLOW_FLAG not in line:
            problems.append(f"{name} does not pass {_WORKFLOW_FLAG}")

    if not problems:
        for workflow_ref, expected in _RUNNING_WORKFLOW.items():
            actual = _derived_workflow_file(script, workflow_ref)
            if actual != expected:
                problems.append(f"{workflow_ref} resolved to {actual!r}, expected {expected!r}")

    assert not problems, "fixture-load workflow lookup regressed:\n" + "\n".join(problems)


def _script_before_list_and_load(script: str) -> str:
    """Return the fixture-load script lines that run before ``list`` and ``load``."""
    prefix: list[str] = []
    for line in script.splitlines():
        if re.search(r"livingproof-results-github-actions\s+(list|load)\b", line):
            return "\n".join(prefix)
        prefix.append(line)
    raise AssertionError("list and load commands are missing from verify-fixture-load")


def test_verify_fixture_load_rejects_an_empty_workflow_file():
    """An empty derived WORKFLOW_FILE fails before list or load run."""
    job = _job(_VERIFY_WORKFLOW.read_text(encoding="utf-8"), "verify-fixture-load")
    prefix = _script_before_list_and_load(_fixture_load_script(job))
    assert "livingproof-results-github-actions" not in prefix

    empty = subprocess.run(
        ["bash", "-c", prefix],
        check=False,
        capture_output=True,
        text=True,
        env={"WORKFLOW_REF": "", "PATH": "/usr/bin:/bin"},
    )
    assert empty.returncode != 0, "empty WORKFLOW_FILE must fail before list and load"
    assert "WORKFLOW_FILE is empty" in empty.stderr

    caller = f"{_WORKFLOW_DIR}/release.yml@refs/heads/main"
    resolved = subprocess.run(
        ["bash", "-c", prefix + '\nprintf "%s" "$WORKFLOW_FILE"'],
        check=False,
        capture_output=True,
        text=True,
        env={"WORKFLOW_REF": caller, "PATH": "/usr/bin:/bin"},
    )
    assert resolved.returncode == 0, resolved.stderr
    assert resolved.stdout == "release.yml"


def test_verify_fixture_load_opts_into_pull_requests_only_on_pr_events_and_skips_merge_group():
    """Workflow-history verification opts into PRs on pull_request events and skips merge_group."""
    job = _job(_VERIFY_WORKFLOW.read_text(encoding="utf-8"), "verify-fixture-load")
    assert "if: github.event_name != 'merge_group'" in job
    assert "GITHUB_EVENT_NAME: ${{ github.event_name }}" in job

    script = _fixture_load_script(job)
    invocations = _invocations(script)
    assert [name for name, _line in invocations] == ["list", "load"]
    for _name, line in invocations:
        assert "PR_FLAG" in line

    syntax = subprocess.run(
        ["sh", "-n", "-c", re.sub(r"\$\{\{[^}]+\}\}", "expr", script)],
        check=False,
        capture_output=True,
        text=True,
    )
    assert syntax.returncode == 0, syntax.stderr

    prefix = re.sub(
        r"\$\{\{[^}]+\}\}",
        "livingproof-results-0193a8f0-0000-7000-8000-000000000001-r1",
        _script_before_list_and_load(script),
    )
    caller = f"{_WORKFLOW_DIR}/verify.yml@refs/heads/main"
    for event_name, expected in [("pull_request", "--include-pull-requests"), ("push", "")]:
        checked = subprocess.run(
            ["sh", "-e", "-c", prefix + '\nprintf "%s" "$PR_FLAG"'],
            check=False,
            capture_output=True,
            text=True,
            env={"WORKFLOW_REF": caller, "GITHUB_EVENT_NAME": event_name, "PATH": "/usr/bin:/bin"},
        )
        assert checked.returncode == 0, checked.stderr
        assert checked.stdout == expected
