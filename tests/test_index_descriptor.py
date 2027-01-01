# SPDX-License-Identifier: Apache-2.0
"""load writes an honest index.json descriptor: limit, more_available and source."""

import json
import zipfile

import pytest
from click.testing import CliRunner
from livingproof_results import conformance_problems

from livingproof_results_github_actions import adapter
from livingproof_results_github_actions.cli import results_github_actions
from test_adapter import _make_run_archive

OWNER, REPO = "Living-Proof-Labs", "demo"


def _run_id(n: int) -> str:
    return f"0194f0f0-0000-7000-8000-{n:012d}"


def _history(tmp_path, available: int):
    """A default-branch workflow with AVAILABLE runs, newest first, one artifact each."""
    archives = {
        str(900 + n): _make_run_archive(tmp_path / f"a{n}", _run_id(n))
        for n in range(1, available + 1)
    }
    downloaded: list[str] = []

    def fetch_json(url: str, _token: str) -> dict:
        if url.endswith(f"/repos/{OWNER}/{REPO}"):
            return {"default_branch": "trunk"}
        if "/actions/workflows?" in url:
            return {"workflows": [{"id": 7, "name": "Verify", "path": ".github/workflows/v.yml"}]}
        if "/actions/workflows/7/runs?" in url:
            return {
                "workflow_runs": [
                    {"id": n, "event": "push", "head_branch": "trunk"}
                    for n in range(available, 0, -1)
                ]
            }
        n = int(url.split("/actions/runs/")[1].split("/")[0])
        return {"artifacts": [{"id": 900 + n, "name": f"livingproof-results-{n}"}]}

    def fetch_zip(_o, _r, artifact_id, _t):
        downloaded.append(artifact_id)
        return archives[artifact_id]

    return fetch_json, fetch_zip, downloaded


def _load(tmp_path, available, limit, **kwargs):
    fetch_json, fetch_zip, downloaded = _history(tmp_path, available)
    out = tmp_path / "out"
    loaded = adapter.load_workflow_artifact(
        OWNER,
        REPO,
        "v.yml",
        out,
        "tok",
        limit=limit,
        json_fetcher=fetch_json,
        zip_fetcher=fetch_zip,
        **kwargs,
    )
    index = json.loads((out / "index.json").read_text(encoding="utf-8"))
    return out, loaded, index, downloaded


@pytest.mark.parametrize(
    ("available", "listed", "more_available"),
    [(1, [1], False), (3, [1, 2, 3], False), (4, [2, 3, 4], True), (6, [4, 5, 6], True)],
)
def test_load_records_the_limit_and_whether_more_runs_exist(
    tmp_path, available, listed, more_available
):
    out, loaded, index, _ = _load(tmp_path, available, 3)
    assert (index["limit"], index["count"], index["more_available"]) == (
        3,
        len(listed),
        more_available,
    )
    assert [entry["id"] for entry in index["runs"]] == [_run_id(n) for n in listed]
    assert sorted(p.name for p in (out / "runs").iterdir()) == [_run_id(n) for n in listed]
    assert sorted(loaded["runs"]) == [_run_id(n) for n in listed]
    assert set(loaded["manifests"]) == set(loaded["runs"])
    assert (loaded["limit"], loaded["more_available"]) == (3, more_available)
    assert conformance_problems(out) == []


def test_load_fetches_exactly_limit_plus_one_artifacts(tmp_path):
    _, _, _, downloaded = _load(tmp_path, 6, 3)
    assert downloaded == ["906", "905", "904", "903"]


def test_load_records_the_repository_and_default_branch_as_source(tmp_path):
    _, loaded, index, _ = _load(tmp_path, 2, 20)
    expected = {"kind": "github-actions-artifacts", "location": f"{OWNER}/{REPO}", "ref": "trunk"}
    assert index["source"] == expected
    assert loaded["source"] == expected


def test_load_with_pull_requests_records_no_single_branch(tmp_path):
    _, _, index, _ = _load(tmp_path, 2, 20, include_pull_requests=True)
    assert index["source"] == {"kind": "github-actions-artifacts", "location": f"{OWNER}/{REPO}"}


@pytest.mark.parametrize(
    "flags",
    [
        {"include_workflow_dispatch": True},
        {"include_pull_requests": True, "include_workflow_dispatch": True},
    ],
    ids=["workflow-dispatch", "both"],
)
def test_load_with_workflow_dispatch_records_no_single_branch(tmp_path, flags):
    _, loaded, index, _ = _load(tmp_path, 2, 20, **flags)
    expected = {"kind": "github-actions-artifacts", "location": f"{OWNER}/{REPO}"}
    assert index["source"] == expected
    assert loaded["source"] == expected


def test_direct_artifact_load_records_the_repository_and_no_limit(tmp_path):
    archive = _make_run_archive(tmp_path / "one", _run_id(1))
    out = tmp_path / "out"
    adapter.load_artifact(f"{OWNER}/{REPO}#42", out, "tok", fetcher=lambda *_a: archive)
    index = json.loads((out / "index.json").read_text(encoding="utf-8"))
    assert index["source"] == {"kind": "github-actions-artifacts", "location": f"{OWNER}/{REPO}"}
    assert (index["limit"], index["more_available"]) == (None, False)


def test_cli_load_json_reports_limit_and_more_available(tmp_path, monkeypatch):
    fetch_json, fetch_zip, _ = _history(tmp_path, 3)
    monkeypatch.setattr(adapter, "_github_get_json", fetch_json)
    monkeypatch.setattr(adapter, "download_artifact_zip", fetch_zip)
    out = tmp_path / "cli-out"
    res = CliRunner().invoke(
        results_github_actions,
        [
            "load",
            f"{OWNER}/{REPO}",
            "--workflow",
            "v.yml",
            "--limit",
            "2",
            "--output",
            str(out),
            "--json",
        ],
        env={"GH_TOKEN": "tok"},
    )
    assert res.exit_code == 0, res.output
    payload = json.loads(res.output)
    assert (payload["limit"], payload["more_available"]) == (2, True)
    assert len(payload["runs"]) == 2
    assert sorted(p.name for p in (out / "runs").iterdir()) == sorted(payload["runs"])


def test_load_keeps_newest_workflow_runs_without_saving_older_extra_run(tmp_path):
    # Workflow discovery order (newest workflow run first) has ascending UUIDv7 IDs.
    archives = {
        "903": _make_run_archive(tmp_path / "w3", _run_id(1)),
        "902": _make_run_archive(tmp_path / "w2", _run_id(2)),
        "901": _make_run_archive(tmp_path / "w1", _run_id(3)),
    }

    def fetch_json(url: str, _token: str) -> dict:
        if url.endswith(f"/repos/{OWNER}/{REPO}"):
            return {"default_branch": "trunk"}
        if "/actions/workflows?" in url:
            return {"workflows": [{"id": 7, "name": "Verify", "path": ".github/workflows/v.yml"}]}
        if "/actions/workflows/7/runs?" in url:
            return {
                "workflow_runs": [
                    {"id": 3, "event": "push", "head_branch": "trunk"},
                    {"id": 2, "event": "push", "head_branch": "trunk"},
                    {"id": 1, "event": "push", "head_branch": "trunk"},
                ]
            }
        n = int(url.split("/actions/runs/")[1].split("/")[0])
        return {"artifacts": [{"id": 900 + n, "name": f"livingproof-results-{n}"}]}

    out = tmp_path / "out"
    loaded = adapter.load_workflow_artifact(
        OWNER,
        REPO,
        "v.yml",
        out,
        "tok",
        limit=2,
        json_fetcher=fetch_json,
        zip_fetcher=lambda _o, _r, aid, _t: archives[aid],
    )
    index = json.loads((out / "index.json").read_text(encoding="utf-8"))
    expected = [_run_id(1), _run_id(2)]
    assert loaded["runs"] == expected
    assert [entry["id"] for entry in index["runs"]] == expected
    assert sorted(p.name for p in (out / "runs").iterdir()) == expected
    assert (index["limit"], index["count"], index["more_available"]) == (2, 2, True)
    assert conformance_problems(out) == []


def test_load_still_rejects_corrupt_extra_run_used_for_more_available(tmp_path):
    fetch_json, fetch_zip, _ = _history(tmp_path, 2)
    out = tmp_path / "corrupt-extra"

    def corrupt_older(owner, repo, artifact_id, token):
        if artifact_id == "901":
            return b"not a zip archive"
        return fetch_zip(owner, repo, artifact_id, token)

    with pytest.raises(zipfile.BadZipFile):
        adapter.load_workflow_artifact(
            OWNER,
            REPO,
            "v.yml",
            out,
            "tok",
            limit=1,
            json_fetcher=fetch_json,
            zip_fetcher=corrupt_older,
        )
    assert not out.exists()


def test_load_into_existing_store_with_older_run_derives_more_available(tmp_path):
    existing_archive = _make_run_archive(tmp_path / "existing", _run_id(1))
    out = tmp_path / "existing-out"
    adapter.load_artifact(f"{OWNER}/{REPO}#42", out, "tok", fetcher=lambda *_a: existing_archive)
    fetch_json, _, _ = _history(tmp_path, 2)
    # Workflow has only run 2 (newer) while run 1 already exists in out/runs/.
    archives = {"902": _make_run_archive(tmp_path / "w2", _run_id(2))}

    def only_run_two(url: str, token: str) -> dict:
        if "/actions/workflows/7/runs?" in url:
            return {"workflow_runs": [{"id": 2, "event": "push", "head_branch": "trunk"}]}
        return fetch_json(url, token)

    loaded = adapter.load_workflow_artifact(
        OWNER,
        REPO,
        "v.yml",
        out,
        "tok",
        limit=1,
        json_fetcher=only_run_two,
        zip_fetcher=lambda _o, _r, aid, _t: archives[aid],
    )
    index = json.loads((out / "index.json").read_text(encoding="utf-8"))
    assert loaded["runs"] == [_run_id(2)]
    assert (index["limit"], index["count"], index["more_available"]) == (1, 1, True)
    assert [entry["id"] for entry in index["runs"]] == [_run_id(2)]
    assert conformance_problems(out) == []
