# SPDX-License-Identifier: Apache-2.0
"""Keep current History available without rewriting or accepting corrupt legacy evidence."""

import json
import shutil
from urllib.parse import parse_qs, urlparse

import pytest
from click.testing import CliRunner
from livingproof_results import RunVerificationError

from conftest import ROOT, make_run, snapshot, zip_tree
from livingproof_results_github_actions import adapter
from livingproof_results_github_actions.cli import results_github_actions

LEGACY = ROOT / "fixtures" / "history-legacy"
LEGACY_ID = "019b0fc0-0000-7000-8000-000000000001"
REPO = "Living-Proof-Labs/example"


def _make_archive(tmp_path, name, *, run_id=None):
    base = tmp_path / name
    source = tmp_path / f"{name}-source"
    run_id = make_run(source, name.encode(), run_id=run_id)
    folder = base / "runs" / run_id
    folder.parent.mkdir(parents=True)
    source.rename(folder)
    return run_id, zip_tree(base), (folder / "run.json").read_bytes()


def _configure(monkeypatch, *, runs, archives):
    downloaded = []

    def github_json(url, _token):
        if url.endswith(f"/repos/{REPO}"):
            return {"default_branch": "trunk"}
        if "/actions/workflows?" in url:
            return {"workflows": [{"id": 88, "path": ".github/workflows/verify.yml"}]}
        if "/actions/workflows/88/runs?" in url:
            query = parse_qs(urlparse(url).query)
            page = int(query.get("page", ["1"])[0])
            per_page = int(query["per_page"][0])
            return {"workflow_runs": runs[(page - 1) * per_page : page * per_page]}
        for id_, (name, _) in archives.items():
            if f"/actions/runs/{id_}/artifacts?" in url:
                return {"artifacts": [{"id": int(id_), "name": name}]}
        raise AssertionError(f"Unexpected GitHub URL: {url}")

    def download(_owner, _repo, id_, _token):
        assert id_ != "103", "PR Results must not be collected into default-branch History"
        downloaded.append(id_)
        return archives[id_][1]

    monkeypatch.setattr(adapter, "_github_get_json", github_json)
    monkeypatch.setattr(adapter, "download_artifact_zip", download)
    monkeypatch.setenv("GH_TOKEN", "fixture-token")
    return downloaded


def _legacy_archive(tmp_path, variant):
    if variant in ("intact", "wrong-name", "wrong-revision", "noncanonical"):
        return zip_tree(LEGACY)
    copy = tmp_path / "legacy-copy"
    shutil.copytree(LEGACY, copy)
    run = copy / "runs" / LEGACY_ID
    if variant == "wrong-folder":
        run.rename(run.with_name("019b0fc0-0000-7000-8000-000000000002"))
    elif variant == "bad-hash":
        (run / "media" / "evidence.txt").write_bytes(b"modified evidence")
    elif variant == "hybrid":
        manifest_file = run / "run.json"
        manifest = json.loads(manifest_file.read_text(encoding="utf-8"))
        manifest["artifacts"][0]["size_bytes"] = 7
        manifest_file.write_text(json.dumps(manifest), encoding="utf-8")
    else:
        raise AssertionError(variant)
    return zip_tree(copy)


def _serve_case(
    tmp_path, monkeypatch, *, variant=None, current=True, matching_id=False, older=False
):
    if matching_id and older:
        raise AssertionError("not a useful fixture")
    pr_id, pr_zip, _ = _make_archive(tmp_path, "pr", run_id="019b0fc0-0000-7000-8000-000000000103")
    runs = [{"id": 103, "event": "pull_request", "head_branch": "trunk"}]
    archives = {"103": (f"livingproof-results-{pr_id}-r1", pr_zip)}
    current_id, current_manifest = None, None
    if current:
        current_id, current_zip, current_manifest = _make_archive(
            tmp_path,
            "current",
            run_id=LEGACY_ID if matching_id else "019b0fc0-0000-7000-8000-000000000102",
        )
        runs.append({"id": 102, "event": "push", "head_branch": "trunk"})
        archives["102"] = (f"livingproof-results-{current_id}-r1", current_zip)
    if variant:
        legacy_id = pr_id if variant == "wrong-name" else LEGACY_ID
        revision = 2 if variant == "wrong-revision" else 1
        name = f"livingproof-results-{legacy_id}-r{revision}"
        if variant == "noncanonical":
            name = "livingproof-results-old-custom-name"
        runs.append({"id": 101, "event": "workflow_dispatch", "head_branch": "trunk"})
        archives["101"] = (name, _legacy_archive(tmp_path, variant))
    if older:
        older_id, older_zip, _ = _make_archive(
            tmp_path, "older", run_id="019b0fc0-0000-7000-8000-000000000100"
        )
        runs.append({"id": 100, "event": "push", "head_branch": "trunk"})
        archives["100"] = (f"livingproof-results-{older_id}-r1", older_zip)
    downloaded = _configure(monkeypatch, runs=runs, archives=archives)
    return downloaded, current_id, current_manifest


def _load_cli(tmp_path, *args):
    return CliRunner().invoke(
        results_github_actions,
        [
            "load",
            REPO,
            "--workflow",
            "verify.yml",
            "--output",
            str(tmp_path / "history"),
            "--prefix",
            "livingproof-results-",
            "--json",
            *args,
        ],
    )


@pytest.mark.parametrize("legacy_variant", [None, "intact"])
def test_history_excludes_pull_requests_and_keeps_current_runs(
    tmp_path, monkeypatch, legacy_variant
):
    before = snapshot(LEGACY)
    downloaded, current_id, current_manifest = _serve_case(
        tmp_path, monkeypatch, variant=legacy_variant
    )
    loaded = _load_cli(tmp_path)
    assert loaded.exit_code == 0, loaded.output
    assert downloaded == (["102", "101"] if legacy_variant else ["102"])
    result = json.loads(loaded.stdout)
    assert result["runs"] == [current_id]
    assert result["source"]["ref"] == "trunk"
    index = json.loads((tmp_path / "history" / "index.json").read_text(encoding="utf-8"))
    assert [run["id"] for run in index["runs"]] == [current_id]
    assert (
        tmp_path / "history" / "runs" / current_id / "run.json"
    ).read_bytes() == current_manifest
    assert not (tmp_path / "history" / "runs" / LEGACY_ID).exists()
    if legacy_variant:
        assert "unsupported Results v3" in loaded.stderr
        assert f"{REPO}#101" in loaded.stderr
    else:
        assert not loaded.stderr
    assert snapshot(LEGACY) == before


@pytest.mark.parametrize(
    ("variant", "problem"),
    [
        ("bad-hash", "sha256 mismatch"),
        ("wrong-name", "does not match legacy run"),
        ("wrong-folder", "does not match legacy run"),
        ("wrong-revision", "does not match legacy run"),
        ("hybrid", "failed verification"),
        ("noncanonical", "failed verification"),
    ],
)
def test_invalid_or_unidentified_old_candidate_aborts_batch(
    tmp_path, monkeypatch, variant, problem
):
    downloaded, _, _ = _serve_case(tmp_path, monkeypatch, variant=variant)
    result = _load_cli(tmp_path)
    assert result.exit_code == 1, result.output
    assert downloaded == ["102", "101"]
    assert problem in result.stderr
    assert "Omitted" not in result.stderr
    assert not (tmp_path / "history").exists()


def test_legacy_only_history_fails_with_diagnostic(tmp_path, monkeypatch):
    _serve_case(tmp_path, monkeypatch, variant="intact", current=False)
    result = _load_cli(tmp_path)
    assert result.exit_code == 1, result.output
    assert "Only 1 verified but unsupported Results v3" in result.stderr
    assert not (tmp_path / "history").exists()


def test_legacy_is_not_counted_toward_limit_or_more_available(tmp_path, monkeypatch):
    monkeypatch.setattr(adapter, "MAX_PAGE_LIMIT", 2)
    downloaded, current_id, _ = _serve_case(tmp_path, monkeypatch, variant="intact", older=True)
    result = _load_cli(tmp_path, "--limit", "1")
    assert result.exit_code == 0, result.output
    assert downloaded == ["102", "101", "100"]
    data = json.loads(result.stdout)
    assert data["runs"] == [current_id]
    assert data["limit"] == 1
    assert data["more_available"] is True
    assert sorted(p.name for p in (tmp_path / "history" / "runs").iterdir()) == [current_id]


def test_legacy_and_current_same_revision_conflict(tmp_path, monkeypatch):
    _serve_case(tmp_path, monkeypatch, variant="intact", matching_id=True)
    result = _load_cli(tmp_path)
    assert result.exit_code == 1, result.output
    assert f"Conflicting snapshots for {LEGACY_ID!r} r1" in result.stderr
    assert not (tmp_path / "history").exists()


def test_explicit_legacy_artifact_load_stays_strict(tmp_path):
    out = tmp_path / "explicit"
    with pytest.raises(RunVerificationError, match="size_bytes"):
        adapter.load_artifact(
            f"{REPO}#101",
            out,
            "fixture-token",
            fetcher=lambda *_: zip_tree(LEGACY),
        )
    assert not out.exists()


def test_legacy_dispatch_is_excluded_by_default_and_strict_when_requested(tmp_path, monkeypatch):
    current_id, current_zip, _ = _make_archive(tmp_path, "current")
    downloaded = _configure(
        monkeypatch,
        runs=[
            {"id": 102, "event": "push", "head_branch": "trunk"},
            {
                "id": 101,
                "event": "workflow_dispatch",
                "head_branch": "preview",
                "head_repository": {"full_name": REPO},
            },
        ],
        archives={
            "102": (f"livingproof-results-{current_id}-r1", current_zip),
            "101": (f"livingproof-results-{LEGACY_ID}-r1", zip_tree(LEGACY)),
        },
    )
    default = _load_cli(tmp_path / "default")
    assert default.exit_code == 0, default.output
    assert downloaded == ["102"]
    assert json.loads(default.stdout)["runs"] == [current_id]

    downloaded.clear()
    opted_in = _load_cli(tmp_path / "opted-in", "--include-workflow-dispatch")
    assert downloaded == ["102", "101"]
    assert opted_in.exit_code == 1, opted_in.output
    assert "size_bytes" in opted_in.stderr
    assert "Omitted" not in opted_in.stderr
    assert not (tmp_path / "opted-in" / "history").exists()
