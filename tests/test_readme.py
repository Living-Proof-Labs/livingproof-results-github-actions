# SPDX-License-Identifier: Apache-2.0
"""The README may name only commands this CLI registers.

Checked scope:

* banned unreleased wording anywhere in ``README.md``
* backticked names on the single ``Status:`` line
* ``livingproof-results-github-actions <subcommand>`` invocations inside
  fenced code blocks

``livingproof results-github-actions``, ``livingproof-results verify``, and
the API functions ``save_run`` and ``load_run`` are not commands of this
program. This test does not look for them in ``--help``.
"""

import re
from pathlib import Path

from click.testing import CliRunner

from livingproof_results_github_actions.cli import results_github_actions

_README = Path(__file__).resolve().parents[1] / "README.md"

# Matched case-insensitively. The last phrase is the issue's scope wording.
_BANNED_PHRASES = (
    "design only",
    "not yet approved to build",
    "none of it is built yet",
    "nothing described here is built",
)

_FENCED_BLOCK = re.compile(r"```[^\n]*\n(.*?)```", re.DOTALL)
_CLI_INVOCATION = re.compile(r"(?<![\w-])livingproof-results-github-actions\s+([a-z][a-z0-9-]*)\b")
_BACKTICK = re.compile(r"`([^`]+)`")
_COMMAND_ROW = re.compile(r"^  ([a-z][a-z0-9-]*)(?:\s{2,}|$)")


def _readme_text() -> str:
    return _README.read_text(encoding="utf-8")


def _status_line(text: str) -> str:
    for line in text.splitlines():
        if line.startswith("Status:"):
            return line
    raise AssertionError("README has no Status: line")


def _help_text() -> str:
    result = CliRunner().invoke(results_github_actions, ["--help"])
    assert result.exit_code == 0, result.output
    return result.output


def _commands_section(help_text: str) -> set[str]:
    """Return names from the Commands section, not from the group description.

    The description is "Stage, list, and retrieve...", so a substring search
    still sees ``list`` when that command is not registered.
    """
    lines = help_text.splitlines()
    try:
        start = next(index for index, line in enumerate(lines) if line.strip() == "Commands:")
    except StopIteration as exc:
        raise AssertionError(f"Commands section missing from --help:\n{help_text}") from exc
    names: set[str] = set()
    for line in lines[start + 1 :]:
        if not line.strip():
            break
        match = _COMMAND_ROW.match(line)
        if match:
            names.add(match.group(1))
    assert names, f"parsed no commands from --help:\n{help_text}"
    return names


def test_readme_matches_the_released_cli():
    text = _readme_text()
    banned = [phrase for phrase in _BANNED_PHRASES if phrase in text.lower()]
    assert not banned, banned

    named = _BACKTICK.findall(_status_line(text))
    assert named, "Status line names no commands"

    commands = _commands_section(_help_text())
    missing = [name for name in named if name not in commands]
    assert not missing, f"{missing} missing from Commands section {sorted(commands)}"

    invoked = [
        match.group(1)
        for block in _FENCED_BLOCK.findall(text)
        for match in _CLI_INVOCATION.finditer(block)
    ]
    missing_examples = [name for name in invoked if name not in commands]
    assert not missing_examples, (
        f"{missing_examples} missing from Commands section {sorted(commands)}"
    )


_REPO_PREFIX = re.compile(
    r"^https://github\.com/Living-Proof-Labs/livingproof-results-github-actions/"
    r"(?:blob|tree)/main/([^?#]+)"
)
_INLINE_LINK = re.compile(r"!?\[[^\]]*\]\(\s*<?([^)\s>]+)>?(?:\s+[\"'][^\"']*[\"'])?\s*\)")
_REF_DEF = re.compile(r"^\s*\[[^\]]+\]:\s*<?([^\s>]+)>?", re.MULTILINE)
_HTML_ATTR = re.compile(r"""(?:href|src)\s*=\s*["']([^"']+)["']""", re.IGNORECASE)


def _strip_fenced_blocks(text: str) -> str:
    return _FENCED_BLOCK.sub("", text)


def _extract_readme_targets(text: str) -> list[str]:
    body = _strip_fenced_blocks(text)
    targets: list[str] = []
    targets.extend(match.group(1) for match in _INLINE_LINK.finditer(body))
    targets.extend(match.group(1) for match in _REF_DEF.finditer(body))
    targets.extend(match.group(1) for match in _HTML_ATTR.finditer(body))
    return targets


def test_readme_links_are_absolute_and_repo_paths_exist():
    root = _README.parent
    targets = _extract_readme_targets(_readme_text())
    assert targets, "expected links in README.md"

    non_https = [target for target in targets if not target.startswith("https://")]
    assert not non_https, f"README.md has non-HTTPS or relative link targets: {non_https}"

    missing_paths: list[str] = []
    for target in targets:
        match = _REPO_PREFIX.match(target)
        if match:
            rel_path = match.group(1).rstrip("/")
            if not (root / rel_path).exists():
                missing_paths.append(rel_path)
    assert not missing_paths, f"README.md links to nonexistent repo paths: {missing_paths}"
