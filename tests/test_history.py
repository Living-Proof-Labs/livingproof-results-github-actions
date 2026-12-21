# SPDX-License-Identifier: Apache-2.0
"""Tests for generic default-branch history selection and revision overlay."""

from __future__ import annotations

import hashlib
import io
import json
import shutil
import time
import zipfile
from pathlib import Path
from typing import Any

import pytest
from click.testing import CliRunner
from livingproof_results import RunWriter, assert_conforms, rebuild_index, save_run

from livingproof_results_github_actions import adapter, history
from livingproof_results_github_actions.cli import results_github_actions


def _make_run_store(
    root: Path,
    name: str,
    *,
    trial: str = "walk-hallway",
    verdict: str = "PASS",
    revision: int = 1,
    predecessor_sha256: str | None = None,
    run_id: str | None = None,
    extra_evaluator: str | None = None,
) -> tuple[Path, str, Path]:
    src = root / f"{name}-src"
    evidence = root / f"{name}-evidence.txt"
    evidence.parent.mkdir(parents=True, exist_ok=True)
    evidence.write_text(f"evidence for {name}\n", encoding="utf-8")
    writer = RunWriter(src, run_id=run_id) if run_id is not None else RunWriter(src)
    writer.add_file(
        evidence,
        "file",
        title="Sample evidence",
        description="Synthetic fixture evidence.",
        dest="media/sample.txt",
    )
    writer.add_evaluator("base-eval", title="Base evaluator", version="1.0.0", verdict=verdict)
    if extra_evaluator is not None:
        writer.add_evaluator(
            extra_evaluator, title=f"Evaluator {extra_evaluator}", version="1.0.0", verdict=verdict
        )
    writer.finish(trial=trial, verdict=verdict, provenance={"robot": {"name": "fixture-bot"}})
    if revision > 1:
        manifest_path = src / "run.json"
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        manifest["revision"] = revision
        if predecessor_sha256 is not None:
            manifest["predecessor_sha256"] = predecessor_sha256
        manifest_path.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    store = root / f"store-{name}"
    stored_folder = save_run(store, src)
    return store, writer.id, stored_folder


def _zip_store(store: Path, *, override_entries: dict[str, bytes] | None = None) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as archive:
        for path in sorted(store.rglob("*")):
            if path.is_file() and path.name != "index.json":
                archive.write(path, path.relative_to(store).as_posix())
        if override_entries:
            for entry_name, content in override_entries.items():
                archive.writestr(entry_name, content)
    return buf.getvalue()


def _sha256_digest(data: bytes) -> str:
    return "sha256:" + hashlib.sha256(data).hexdigest()


def _trusted_run(
    *,
    workflow: str = ".github/workflows/revision.yml",
    event: str = "workflow_dispatch",
    branch: str = "main",
    repo: str = "Living-Proof-Labs/demo",
    status: str = "completed",
    conclusion: str = "success",
) -> dict[str, Any]:
    return {
        "path": workflow,
        "event": event,
        "head_branch": branch,
        "head_repository": {"full_name": repo},
        "status": status,
        "conclusion": conclusion,
    }


def test_successful_producers_only_filters_and_preserves_page_length():
    page_1 = {
        "workflow_runs": [
            {"id": 1, "status": "in_progress", "conclusion": None, "event": "push"},
            {"id": 2, "status": "completed", "conclusion": "failure", "event": "push"},
            {"id": 3, "status": "completed", "conclusion": "cancelled", "event": "push"},
            {"id": 4, "status": "completed", "conclusion": "success", "event": "push"},
        ]
    }
    artifacts_payload = {"artifacts": [{"id": 99, "name": "livingproof-results-x"}]}

    def fetch(url: str, token: str) -> dict[str, Any]:
        return page_1 if "/runs?" in url else artifacts_payload

    wrapped = history.successful_producers_only(fetch)
    filtered = wrapped("https://api.github.com/repos/o/r/actions/workflows/1/runs?per_page=4", "t")
    assert len(filtered["workflow_runs"]) == 4
    assert filtered["workflow_runs"][0]["id"] == 4
    assert all(r == {"event": "merge_group"} for r in filtered["workflow_runs"][1:])
    assert wrapped("https://api.github.com/repos/o/r/actions/runs/4/artifacts", "t") == (
        artifacts_payload
    )


def test_download_listed_artifact_wraps_file_not_found():
    def missing(*_args: str) -> bytes:
        raise FileNotFoundError("not ready")

    with pytest.raises(history.HistoryDownloadError, match="artifact 123"):
        history._download_listed_artifact("o", "r", "123", "t", zip_fetcher=missing)


def test_load_default_branch_history_skips_in_progress_and_reads_next_page(tmp_path):
    store, run_id, _ = _make_run_store(tmp_path, "completed")
    archive = _zip_store(store)
    art_name = f"livingproof-results-{run_id}-r1"

    def json_fetcher(url: str, _token: str) -> dict[str, Any]:
        if url.endswith("/repos/o/r"):
            return {"default_branch": "main"}
        if "/actions/workflows?" in url:
            return {
                "workflows": [
                    {"id": 7, "name": "Verify", "path": ".github/workflows/verify-and-report.yml"}
                ]
            }
        if "/workflows/7/runs?" in url and "page=2" not in url:
            return {
                "workflow_runs": [
                    {"id": 100 + i, "status": "in_progress", "conclusion": None, "event": "push"}
                    for i in range(100)
                ]
            }
        if "/workflows/7/runs?" in url and "page=2" in url:
            return {
                "workflow_runs": [
                    {
                        "id": 999,
                        "status": "completed",
                        "conclusion": "success",
                        "event": "push",
                        "head_branch": "main",
                        "head_repository": {"full_name": "o/r"},
                    }
                ]
            }
        if "/actions/runs/999/artifacts" in url:
            return {
                "artifacts": [
                    {
                        "id": 55,
                        "name": art_name,
                        "expired": False,
                        "size_in_bytes": len(archive),
                    }
                ]
            }
        raise AssertionError(f"Unexpected URL: {url}")

    output = tmp_path / "loaded"
    result = history.load_default_branch_history(
        "o/r",
        output,
        token="secret-tok",
        limit=5,
        json_fetcher=json_fetcher,
        zip_fetcher=lambda _o, _r, _id, _t: archive,
    )
    assert result["runs"] == [run_id]
    assert_conforms(output)


def test_select_history_results_drops_extra_unlisted_run_and_caps(tmp_path):
    store1, id1, _ = _make_run_store(tmp_path, "r1")
    time.sleep(0.01)
    store2, id2, _ = _make_run_store(tmp_path, "r2")
    time.sleep(0.01)
    store3, id3, _ = _make_run_store(tmp_path, "r3")

    def loader(_repo: str, out: Path, **_kw: Any) -> None:
        save_run(out, store1 / "runs" / id1)
        save_run(out, store2 / "runs" / id2)
        save_run(out, store3 / "runs" / id3)
        rebuild_index(out, limit=2)

    selected, source = history.select_history_results(
        "o/r", tmp_path / "work", limit=2, loader=loader
    )
    assert source == history.DEFAULT_BRANCH_HISTORY
    assert sorted(p.name for p in (selected / "runs").iterdir()) == [id2, id3]


def test_select_history_results_merges_current_results_and_caps(tmp_path):
    old_store, old_id, _ = _make_run_store(tmp_path, "old", verdict="FAIL")
    time.sleep(0.01)
    new_store, new_id, _ = _make_run_store(tmp_path, "new", verdict="PASS")
    new_before = (new_store / "runs" / new_id / "run.json").read_bytes()

    def loader(_repo: str, out: Path, **_kw: Any) -> None:
        save_run(out, old_store / "runs" / old_id)
        rebuild_index(out, limit=1)

    selected, source = history.select_history_results(
        "o/r",
        tmp_path / "work",
        current_results=new_store,
        limit=1,
        loader=loader,
    )
    assert source == history.DEFAULT_BRANCH_HISTORY
    assert [p.name for p in (selected / "runs").iterdir()] == [new_id]
    assert (new_store / "runs" / new_id / "run.json").read_bytes() == new_before


def test_select_history_results_current_results_collision_wins(tmp_path):
    hist_store, shared_id, _ = _make_run_store(tmp_path, "hist", verdict="FAIL")
    current_store, _, _ = _make_run_store(
        tmp_path, "curr", verdict="PASS", run_id=shared_id, extra_evaluator="rerun"
    )

    def loader(_repo: str, out: Path, **_kw: Any) -> None:
        save_run(out, hist_store / "runs" / shared_id)
        rebuild_index(out, limit=5)

    selected, source = history.select_history_results(
        "o/r",
        tmp_path / "work",
        current_results=current_store,
        limit=5,
        loader=loader,
    )
    assert source == history.DEFAULT_BRANCH_HISTORY
    manifest = json.loads((selected / "runs" / shared_id / "run.json").read_text(encoding="utf-8"))
    assert manifest["verdict"] == "PASS"


def test_select_history_results_current_only_when_no_history_exists(tmp_path):
    current_store, current_id, _ = _make_run_store(tmp_path, "first")

    def missing_loader(*_a: Any, **_kw: Any) -> None:
        raise FileNotFoundError("no prior history")

    selected, source = history.select_history_results(
        "o/r",
        tmp_path / "work",
        current_results=current_store,
        fallback_results=tmp_path / "unused-fallback",
        limit=5,
        loader=missing_loader,
    )
    assert source == history.CURRENT_RESULTS
    assert [p.name for p in (selected / "runs").iterdir()] == [current_id]


def test_select_history_results_fallback_and_download_error_handling(tmp_path):
    fb1, fb1_id, _ = _make_run_store(tmp_path, "fb1")
    time.sleep(0.01)
    fb2, fb2_id, _ = _make_run_store(tmp_path, "fb2")
    fb_store = tmp_path / "fb-store"
    save_run(fb_store, fb1 / "runs" / fb1_id)
    save_run(fb_store, fb2 / "runs" / fb2_id)
    rebuild_index(fb_store)

    def missing_loader(*_a: Any, **_kw: Any) -> None:
        raise FileNotFoundError("no history")

    selected, source = history.select_history_results(
        "o/r", tmp_path / "work1", fallback_results=fb_store, limit=1, loader=missing_loader
    )
    assert source == history.FALLBACK_RESULTS
    assert [p.name for p in (selected / "runs").iterdir()] == [fb2_id]
    assert sorted(p.name for p in (fb_store / "runs").iterdir()) == [fb1_id, fb2_id]

    with pytest.raises(history.HistoryPreparationError, match="no fallback"):
        history.select_history_results("o/r", tmp_path / "work2", limit=5, loader=missing_loader)

    def broken_download(*_a: Any, **_kw: Any) -> None:
        raise history.HistoryDownloadError("listed artifact disappeared")

    with pytest.raises(history.HistoryDownloadError, match="disappeared"):
        history.select_history_results(
            "o/r",
            tmp_path / "work3",
            fallback_results=fb_store,
            current_results=fb_store,
            limit=5,
            loader=broken_download,
        )


def test_select_history_results_rejects_missing_current_and_bad_limits(tmp_path):
    with pytest.raises(history.HistoryPreparationError, match="current-results"):
        history.select_history_results(
            "o/r", tmp_path / "w", current_results=tmp_path / "missing", loader=lambda *a, **k: None
        )
    for bad_limit in (0, 21, True, "5"):
        with pytest.raises(history.HistoryPreparationError, match="limit"):
            history.select_history_results(
                "o/r", tmp_path / "w2", limit=bad_limit, loader=lambda *a, **k: None
            )


def test_list_repository_artifacts_paginates_and_quotes_name():
    seen_urls: list[str] = []

    def fetch(url: str, _token: str) -> dict[str, Any]:
        seen_urls.append(url)
        if "page=1" in url:
            return {"artifacts": [{"id": i} for i in range(100)]}
        return {"artifacts": [{"id": 100}]}

    items = history.list_repository_artifacts("o", "r", "t", name="a b/c", json_fetcher=fetch)
    assert len(items) == 101
    assert "name=a%20b%2Fc" in seen_urls[0]


def test_is_trusted_workflow_run_checks_all_fields():
    assert history.is_trusted_workflow_run(
        _trusted_run(repo="living-proof-labs/demo"),
        repo="Living-Proof-Labs/Demo",
        workflow=".github/workflows/revision.yml",
        default_branch="main",
    )
    for overrides in (
        {"workflow": ".github/workflows/other.yml"},
        {"event": "pull_request"},
        {"branch": "feature"},
        {"repo": "evil/demo"},
        {"status": "in_progress"},
        {"conclusion": "failure"},
    ):
        assert not history.is_trusted_workflow_run(
            _trusted_run(**overrides),
            repo="Living-Proof-Labs/Demo",
            workflow=".github/workflows/revision.yml",
            default_branch="main",
        )


def test_find_revision_candidates_pairing_and_filtering():
    run_id = "0193a8f0-0000-7000-8000-000000000001"
    artifacts = [
        {
            "id": 1,
            "name": f"livingproof-results-{run_id}-r1",
            "expired": False,
            "workflow_run": {"id": 10},
        },
        {
            "id": 2,
            "name": f"livingproof-results-{run_id}-r2",
            "expired": True,
            "workflow_run": {"id": 11},
        },
        {
            "id": 3,
            "name": f"livingproof-results-{run_id}-r2",
            "expired": False,
            "workflow_run": {"id": 12},
        },
        {"id": 4, "name": f"paired-{run_id}-r2", "expired": True, "workflow_run": {"id": 12}},
        {"id": 5, "name": f"paired-{run_id}-r2", "expired": False, "workflow_run": {"id": 12}},
        {
            "id": 6,
            "name": f"livingproof-results-{run_id}-r3",
            "expired": False,
            "workflow_run": {"id": 13},
        },
    ]
    runs = {
        11: _trusted_run(),
        12: _trusted_run(),
        13: _trusted_run(event="pull_request"),
    }
    found = history.find_revision_candidates(
        run_id,
        artifacts,
        repo="Living-Proof-Labs/demo",
        default_branch="main",
        revision_workflow=".github/workflows/revision.yml",
        paired_artifact_prefix="paired-",
        run_fetcher=lambda _o, _r, rid, _t: runs[rid],
    )
    assert len(found) == 1
    rank, art, paired = found[0]
    assert (rank, art["id"], paired["id"] if paired else None) == (2, 3, 5)

    # Missing paired artifact for r2 raises HistoryPreparationError
    with pytest.raises(history.HistoryPreparationError, match="paired artifact"):
        history.find_revision_candidates(
            run_id,
            [artifacts[2]],
            repo="Living-Proof-Labs/demo",
            default_branch="main",
            revision_workflow=".github/workflows/revision.yml",
            paired_artifact_prefix="paired-",
            run_fetcher=lambda _o, _r, rid, _t: runs[rid],
        )

    with pytest.raises(history.HistoryPreparationError, match="revision_workflow"):
        history.find_revision_candidates(
            run_id,
            [],
            repo="Living-Proof-Labs/demo",
            default_branch="main",
            revision_workflow="   ",
        )


def test_prepare_history_overlays_highest_revision_and_verifies_output(tmp_path):
    store_a1, id_a, folder_a1 = _make_run_store(tmp_path, "a-r1")
    time.sleep(0.01)
    store_b1, id_b, _ = _make_run_store(tmp_path, "b-r1")
    pred_a1 = hashlib.sha256((folder_a1 / "run.json").read_bytes()).hexdigest()
    store_a2, _, folder_a2 = _make_run_store(
        tmp_path,
        "a-r2",
        run_id=id_a,
        revision=2,
        predecessor_sha256=pred_a1,
        extra_evaluator="rev-two",
    )
    pred_a2 = hashlib.sha256((folder_a2 / "run.json").read_bytes()).hexdigest()
    store_a3, _, _ = _make_run_store(
        tmp_path,
        "a-r3",
        run_id=id_a,
        revision=3,
        predecessor_sha256=pred_a2,
        extra_evaluator="rev-three",
    )
    zip_a2 = _zip_store(store_a2)
    zip_a3 = _zip_store(store_a3)

    def loader(_repo: str, out: Path, **_kw: Any) -> None:
        save_run(out, store_a1 / "runs" / id_a)
        save_run(out, store_b1 / "runs" / id_b)
        rebuild_index(out, limit=20)

    artifacts = [
        {
            "id": 201,
            "name": f"livingproof-results-{id_a}-r2",
            "digest": _sha256_digest(zip_a2),
            "expired": False,
            "workflow_run": {"id": 20},
        },
        {
            "id": 202,
            "name": f"livingproof-results-{id_a}-r3",
            "digest": _sha256_digest(zip_a3),
            "expired": False,
            "workflow_run": {"id": 21},
        },
    ]
    zips = {"201": zip_a2, "202": zip_a3}
    output = tmp_path / "prepared"
    result = history.prepare_history(
        output,
        repo="Living-Proof-Labs/demo",
        default_branch="main",
        revision_workflow=".github/workflows/revision.yml",
        loader=loader,
        artifacts=artifacts,
        run_fetcher=lambda _o, _r, _rid, _t: _trusted_run(),
        zip_fetcher=lambda _o, _r, aid, _t: zips[aid],
        revision_validator=lambda base, winner: base.id == winner.id,
    )
    assert result.source == history.DEFAULT_BRANCH_HISTORY
    assert result.runs == [id_a, id_b]
    assert result.overlaid_runs == [id_a]
    assert result.baseline_runs == [id_b]
    assert_conforms(output)
    manifest_a = json.loads((output / "runs" / id_a / "run.json").read_text(encoding="utf-8"))
    assert manifest_a["revision"] == 3
    assert [ev["id"] for ev in manifest_a["evaluators"]] == ["base-eval", "rev-three"]


def test_overlay_revisions_rejects_bad_digest_colon_path_and_validator(tmp_path):
    store_a1, id_a, folder_a1 = _make_run_store(tmp_path, "a1")
    pred_a1 = hashlib.sha256((folder_a1 / "run.json").read_bytes()).hexdigest()
    store_a2, _, _ = _make_run_store(
        tmp_path, "a2", run_id=id_a, revision=2, predecessor_sha256=pred_a1
    )
    zip_a2 = _zip_store(store_a2)
    base_art = {
        "id": 301,
        "name": f"livingproof-results-{id_a}-r2",
        "digest": _sha256_digest(zip_a2),
        "expired": False,
        "workflow_run": {"id": 30},
    }

    # 1. Digest mismatch leaves no output directory
    out_digest = tmp_path / "out-digest"
    with pytest.raises(history.HistoryPreparationError, match="digest"):
        history.overlay_revisions(
            store_a1,
            out_digest,
            repo="Living-Proof-Labs/demo",
            default_branch="main",
            revision_workflow=".github/workflows/revision.yml",
            artifacts=[{**base_art, "digest": "sha256:" + "0" * 64}],
            run_fetcher=lambda *_a: _trusted_run(),
            zip_fetcher=lambda *_a: zip_a2,
        )
    assert not out_digest.exists()

    # 2. Unsupported digest format rejected
    with pytest.raises(history.HistoryPreparationError, match="digest format"):
        history.overlay_revisions(
            store_a1,
            tmp_path / "out-bad-fmt",
            repo="Living-Proof-Labs/demo",
            default_branch="main",
            revision_workflow=".github/workflows/revision.yml",
            artifacts=[{**base_art, "digest": "md5:abc"}],
            run_fetcher=lambda *_a: _trusted_run(),
            zip_fetcher=lambda *_a: zip_a2,
        )

    # 3. Colon entry in zip rejected by _safe_archive_parts
    bad_zip = _zip_store(store_a2, override_entries={"C:/evil.txt": b"boom"})
    with pytest.raises(ValueError, match="Unsafe archive entry path"):
        adapter._extract_run_folders(bad_zip, tmp_path / "extract-colon")

    # 4. Validator returning False fails atomically
    out_val = tmp_path / "out-val"
    with pytest.raises(history.HistoryPreparationError, match="failed validation"):
        history.overlay_revisions(
            store_a1,
            out_val,
            repo="Living-Proof-Labs/demo",
            default_branch="main",
            revision_workflow=".github/workflows/revision.yml",
            artifacts=[base_art],
            run_fetcher=lambda *_a: _trusted_run(),
            zip_fetcher=lambda *_a: zip_a2,
            revision_validator=lambda _b, _w: False,
        )
    assert not out_val.exists()


def test_overlay_revisions_without_workflow_makes_no_api_calls(tmp_path):
    store, run_id, _ = _make_run_store(tmp_path, "single")
    out = tmp_path / "copied"

    def fail_if_called(*_a: Any, **_kw: Any) -> Any:
        raise AssertionError("Should not call GitHub API without revision_workflow")

    res = history.overlay_revisions(
        store,
        out,
        repo="o/r",
        artifact_lister=fail_if_called,
        run_fetcher=fail_if_called,
        zip_fetcher=fail_if_called,
    )
    assert res.runs == [run_id]
    assert res.overlaid_runs == []
    assert res.baseline_runs == [run_id]
    assert_conforms(out)


def test_prepare_history_refuses_existing_or_nested_output(tmp_path):
    current_store, _, _ = _make_run_store(tmp_path, "curr")
    existing = tmp_path / "exists"
    existing.mkdir()
    with pytest.raises(history.HistoryPreparationError, match="already exists"):
        history.prepare_history(existing, repo="o/r")
    with pytest.raises(history.HistoryPreparationError, match="outside current-results"):
        history.prepare_history(current_store / "nested", repo="o/r", current_results=current_store)


def test_prepare_history_cli_json_and_github_output_never_logs_token(tmp_path, monkeypatch):
    current_store, run_id, _ = _make_run_store(tmp_path, "cli-curr")
    secret = "ghp_supersecret_do_not_log"
    monkeypatch.setenv("GH_TOKEN", secret)

    def fake_select(repo: str, work: Path, **kwargs: Any) -> tuple[Path, str]:
        assert repo == "o/r"
        assert kwargs["token"] == secret
        assert kwargs["current_results"] == current_store
        dst = work / "sel"
        shutil.copytree(current_store, dst)
        return dst, history.CURRENT_RESULTS

    monkeypatch.setattr(history, "select_history_results", fake_select)
    output = tmp_path / "cli-out"
    gh_out = tmp_path / "github-output"
    res = CliRunner().invoke(
        results_github_actions,
        [
            "prepare-history",
            "--repo",
            "o/r",
            "--output",
            str(output),
            "--current-results",
            str(current_store),
            "--github-output",
            str(gh_out),
            "--json",
        ],
    )
    assert res.exit_code == 0, res.output
    assert secret not in res.output
    payload = json.loads(res.output)
    assert payload["runs"] == [run_id]
    assert payload["source"] == "current-results"
    assert payload["overlaid_runs"] == []
    assert payload["count"] == 1
    assert gh_out.read_text(encoding="utf-8") == "runs=1\nsource=current-results\noverlaid=0\n"
    assert_conforms(output)
