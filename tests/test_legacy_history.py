# SPDX-License-Identifier: Apache-2.0
"""Reproduce the Results v3 → v4 history break before changing the loader."""

import json

import pytest
from livingproof_results import RunVerificationError

from conftest import ROOT, make_run, snapshot, zip_tree
from livingproof_results_github_actions import adapter

LEGACY = ROOT / "fixtures" / "history-legacy"
LEGACY_ID = "019b0fc0-0000-7000-8000-000000000001"


def _load_case(tmp_path, *, include_legacy):
    current = tmp_path / "current"
    current_id = make_run(current, b"current main evidence")
    modern_dir = tmp_path / "archive-current" / "runs" / current_id
    modern_dir.parent.mkdir(parents=True)
    current.rename(modern_dir)

    pr = tmp_path / "pr"
    pr_id = make_run(pr, b"pull request evidence")
    pr_dir = tmp_path / "archive-pr" / "runs" / pr_id
    pr_dir.parent.mkdir(parents=True)
    pr.rename(pr_dir)

    runs = [
        {"id": 103, "event": "pull_request", "head_branch": "trunk"},
        {"id": 102, "event": "push", "head_branch": "trunk"},
    ]
    archives = {
        "102": (current_id, zip_tree(tmp_path / "archive-current")),
        "103": (pr_id, zip_tree(tmp_path / "archive-pr")),
    }
    if include_legacy:
        runs.append({"id": 101, "event": "workflow_dispatch", "head_branch": "trunk"})
        archives["101"] = (LEGACY_ID, zip_tree(LEGACY))

    downloaded = []

    def github_json(url, _token):
        if url.endswith("/repos/Living-Proof-Labs/example"):
            return {"default_branch": "trunk"}
        if "/actions/workflows?" in url:
            return {"workflows": [{"id": 88, "path": ".github/workflows/verify.yml"}]}
        if "/actions/workflows/88/runs?" in url:
            return {"workflow_runs": runs}
        for id_, (run_id, _) in archives.items():
            if f"/actions/runs/{id_}/artifacts?" in url:
                return {"artifacts": [{"id": int(id_), "name": f"livingproof-results-{run_id}-r1"}]}
        raise AssertionError(f"Unexpected GitHub URL: {url}")

    def download(_owner, _repo, id_, _token):
        assert id_ != "103", "PR Results must not be collected into default-branch History"
        downloaded.append(id_)
        return archives[id_][1]

    out = tmp_path / "history"
    try:
        result = adapter.load_workflow_artifact(
            "Living-Proof-Labs",
            "example",
            "verify.yml",
            out,
            "fixture-token",
            name_prefix="livingproof-results-",
            limit=20,
            json_fetcher=github_json,
            zip_fetcher=download,
        )
    except RunVerificationError as exc:
        if downloaded != ["102", "101"] or "size_bytes" not in str(exc):
            raise AssertionError(
                f"Wrong reproduction failure after downloads {downloaded}"
            ) from exc
        assert not out.exists(), "Rejected history loads must not partially write their destination"
        raise

    assert downloaded == (["102", "101"] if include_legacy else ["102"])
    assert current_id in result["runs"]
    index = json.loads((out / "index.json").read_text(encoding="utf-8"))
    assert index["source"]["ref"] == "trunk"
    assert pr_id not in {run["id"] for run in index["runs"]}
    assert (out / "runs" / current_id / "run.json").read_bytes() == (
        modern_dir / "run.json"
    ).read_bytes()


def test_history_baseline_excludes_pull_request(tmp_path):
    _load_case(tmp_path, include_legacy=False)


@pytest.mark.xfail(strict=True, raises=RunVerificationError, reason="Results Actions #57")
def test_legacy_save_does_not_block_current_history(tmp_path):
    before = snapshot(LEGACY)
    try:
        _load_case(tmp_path, include_legacy=True)
    finally:
        assert snapshot(LEGACY) == before
