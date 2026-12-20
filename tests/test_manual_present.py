# SPDX-License-Identifier: Apache-2.0
"""Fail if the repository manual, its PR and merge-queue build, or its deploy is removed."""

from __future__ import annotations

import json
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
WORKFLOWS = ROOT / ".github/workflows"
CONFIG = json.loads((ROOT / "tools/manual/manual.json").read_text())


def _block(text: str, header: str, indent: str) -> str:
    """Return the YAML block that starts at ``indent + header`` up to the next sibling."""
    match = re.search(rf"^{indent}{re.escape(header)}\s*$", text, re.MULTILINE)
    assert match, f"missing {header!r}"
    rest = text[match.end() :]
    end = re.search(rf"^{indent}\S", rest, re.MULTILINE)
    return rest[: end.start()] if end else rest


def _job(path: Path, name: str) -> str:
    return _block(_block(path.read_text(), "jobs:", ""), f"{name}:", "  ")


def test_repository_manual_is_present() -> None:
    for rel in (
        "LICENSE",
        "docs/index.md",
        "docs/contribute.md",
        "tools/manual/build.py",
        "tools/manual/manual.json",
        "tools/manual/mkdocs.yml",
        "tools/manual/requirements.lock",
        "tools/manual/tests/test_manual.py",
        ".github/workflows/manual.yml",
        ".github/workflows/manual-previews.yml",
    ):
        assert (ROOT / rel).is_file(), f"missing manual file: {rel}"
    shared = "Living-Proof-Labs/living-proof-labs.github.io/.github/actions/build-manual@"
    manual_yml = (ROOT / ".github/workflows/manual.yml").read_text()
    assert shared in manual_yml, "manual.yml must use shared build-manual action"
    release_yml = (ROOT / ".github/workflows/release.yml").read_text()
    assert shared in release_yml, "release.yml must use shared build-manual action"
    assert "deploy-docs:" in release_yml, "missing deploy-docs job in release.yml"
    assert "publish-pr-previews@" in release_yml, "release.yml must preserve PR previews"
    previews_yml = (ROOT / ".github/workflows/manual-previews.yml").read_text()
    assert "publish-pr-previews.yml@" in previews_yml


def test_manual_config_names_site_and_related_manuals() -> None:
    mkdocs = (ROOT / "tools/manual/mkdocs.yml").read_text()
    site_url = f"https://docs.livingprooflabs.com/{CONFIG['repository']}/"
    assert re.search(rf"^site_url: {re.escape(site_url)}$", mkdocs, re.MULTILINE)
    assert re.search(rf"^site_name: {re.escape(CONFIG['title'])}$", mkdocs, re.MULTILINE)
    assert CONFIG["kind"] in {"cli", "action"}
    assert len(CONFIG["related"]) >= 3


def test_manual_builds_in_verify_on_pull_requests_and_the_merge_queue() -> None:
    verify = (WORKFLOWS / "verify.yml").read_text()
    triggers = _block(verify, "on:", "")
    assert re.search(r"^  pull_request:", triggers, re.MULTILINE)
    assert re.search(r"^  merge_group:", triggers, re.MULTILINE)
    job = _job(WORKFLOWS / "verify.yml", "manual")
    assert "uses: ./.github/workflows/manual.yml" in job
    gate = _job(WORKFLOWS / "verify.yml", "verification-gate")
    needs = re.search(r"^    needs: \[([^\]]*)\]", gate, re.MULTILINE)
    assert needs and "manual" in [n.strip() for n in needs[1].split(",")]
    required = re.search(r"^\s+required-jobs: (.*)$", gate, re.MULTILINE)
    assert required and "manual" in [n.strip() for n in required[1].split(",")]
    manual = (WORKFLOWS / "manual.yml").read_text()
    assert re.search(r"^  workflow_call:", _block(manual, "on:", ""), re.MULTILINE)


def test_pages_deploys_use_shared_action_and_attempt_scoped_artifacts() -> None:
    expected_name = "github-pages-${{ github.run_attempt }}"
    shared_deploy = "Living-Proof-Labs/living-proof-labs.github.io/.github/actions/deploy-pages@"
    shared_previews = (
        "Living-Proof-Labs/living-proof-labs.github.io/.github/workflows/publish-pr-previews.yml@"
    )
    previews = (WORKFLOWS / "manual-previews.yml").read_text()
    assert not re.search(r"uses:\s+actions/deploy-pages@", previews)
    assert not re.search(r"uses:\s+actions/upload-pages-artifact@", previews)
    previews_pin = re.search(rf"{re.escape(shared_previews)}([0-9a-f]{{40}})\b", previews)
    assert previews_pin is not None
    release = (WORKFLOWS / "release.yml").read_text()
    assert not re.search(r"uses:\s+actions/deploy-pages@", release)
    assert not re.search(r"uses:\s+actions/upload-pages-artifact@", release)
    assert f"{shared_deploy}{previews_pin[1]}" in release
    assert f"artifact-name: {expected_name}" in release
    assert f"artifact_name: {expected_name}" in release
