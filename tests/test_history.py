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


def test_list_repository_artifacts_paginates_past_30_pages_and_dedupes():
    from urllib.parse import parse_qs, urlsplit

    seen_urls: list[str] = []

    def fetch(url: str, _token: str) -> dict[str, Any]:
        seen_urls.append(url)
        page = int(parse_qs(urlsplit(url).query)["page"][0])
        if page <= 31:
            return {"artifacts": [{"id": page * 1000 + i, "expired": False} for i in range(100)]}
        # Duplicate artifact ID shifted across pages; non-expired copy must win.
        return {
            "artifacts": [
                {"id": 1000, "expired": True},
                {"id": 99999, "expired": False},
            ]
        }

    items = history.list_repository_artifacts("o", "r", "t", name="a b/c", json_fetcher=fetch)
    assert len(seen_urls) == 32
    assert len(items) == 3101
    assert "name=a%20b%2Fc" in seen_urls[0]
    assert next(item for item in items if item["id"] == 1000)["expired"] is False


def test_list_repository_artifacts_respects_max_pages_and_refuses_truncation():
    def full_page(url: str, _token: str) -> dict[str, Any]:
        return {"total_count": 250, "artifacts": [{"id": i} for i in range(100)]}

    with pytest.raises(history.HistoryPreparationError, match="exceeded max_pages=1"):
        history.list_repository_artifacts("o", "r", "t", max_pages=1, json_fetcher=full_page)

    with pytest.raises(history.HistoryPreparationError, match="max_pages"):
        history.list_repository_artifacts("o", "r", "t", max_pages=0, json_fetcher=full_page)


def test_list_revision_workflow_artifacts_scopes_complete_pages_and_preserves_trust():
    from urllib.parse import parse_qs, urlsplit

    run_id = "0193a8f0-0000-7000-8000-000000000001"
    workflow = ".github/workflows/revision.yml"
    repo = "Living-Proof-Labs/demo"
    seen: list[str] = []
    run_rows = [
        {"id": 10, **_trusted_run(branch="stable")},
        {"id": 11, **_trusted_run(branch="feature")},
        {"id": 12, **_trusted_run(branch="stable", repo="fork/demo")},
        {"id": 13, **_trusted_run(branch="stable", conclusion="failure")},
        {"id": 14, **_trusted_run(branch="stable", workflow=".github/workflows/other.yml")},
        {"id": 15, **_trusted_run(branch="stable", event="push")},
    ]
    run_rows += [{"id": i, **_trusted_run(branch="feature")} for i in range(100, 194)]
    run_rows.append({"id": 20, **_trusted_run(branch="stable")})
    raw_r2 = {
        "id": 300,
        "name": f"livingproof-results-{run_id}-r2",
        "digest": "sha256:" + "1" * 64,
        "workflow_run": {"id": 10, "head_branch": "stable"},
        "expired": False,
    }
    raw_r3 = {
        "id": 400,
        "name": f"livingproof-results-{run_id}-r3",
        "digest": "sha256:" + "2" * 64,
        "workflow_run": {"id": 20, "head_branch": "stable"},
        "expired": False,
    }
    wrong_pair = {
        "id": 301,
        "name": f"paired-{run_id}-r3",
        "workflow_run": {"id": 10},
        "expired": False,
    }
    r2_pair = {
        "id": 302,
        "name": f"paired-{run_id}-r2",
        "workflow_run": {"id": 10},
        "expired": False,
    }
    r3_pair = {
        "id": 401,
        "name": f"paired-{run_id}-r3",
        "workflow_run": {"id": 20},
        "expired": False,
    }
    rows = {
        10: [{"id": i, "name": "unrelated", "workflow_run": {"id": 10}} for i in range(1000, 1100)]
        + [raw_r2, wrong_pair, r2_pair],
        20: [raw_r3, r3_pair],
    }

    def fetch(url: str, _token: str) -> dict[str, Any]:
        seen.append(url)
        parsed = urlsplit(url)
        if parsed.path.endswith("/demo"):
            return {"default_branch": "stable"}
        assert not parsed.path.endswith("/actions/artifacts"), "repository-wide inventory"
        page = int(parse_qs(parsed.query)["page"][0])
        if parsed.path.endswith("/actions/workflows/revision.yml/runs"):
            return {
                "total_count": len(run_rows),
                "workflow_runs": run_rows[(page - 1) * 100 : page * 100],
            }
        rid = int(parsed.path.split("/")[-2])
        batch = rows[rid]
        return {"total_count": len(batch), "artifacts": batch[(page - 1) * 100 : page * 100]}

    found = history.list_revision_workflow_artifacts(
        "Living-Proof-Labs", "demo", "token", revision_workflow=workflow, json_fetcher=fetch
    )
    assert len(seen) == 6
    assert raw_r2 in found and raw_r3 in found
    trusted = {row["id"]: row for row in run_rows}
    revisions = history.find_revision_candidates(
        run_id,
        found,
        repo=repo,
        default_branch="stable",
        revision_workflow=workflow,
        paired_artifact_prefix="paired-",
        run_fetcher=lambda _o, _r, rid, _t: trusted[rid],
    )
    assert [(rank, art["id"], pair["id"]) for rank, art, pair in revisions] == [
        (2, 300, 302),
        (3, 400, 401),
    ]


@pytest.mark.parametrize("problem", ["short", "count", "denied", "duplicate", "wrong_identity"])
def test_list_revision_workflow_artifacts_refuses_incomplete_or_denied(problem):
    def fetch(url: str, _token: str) -> dict[str, Any]:
        if "/workflows/" in url:
            return {
                "total_count": 1,
                "workflow_runs": [{"id": 10, **_trusted_run()}],
            }
        if "page=2" in url:
            if problem == "denied":
                raise RuntimeError("GitHub Actions API request failed with HTTP 403.")
            return {
                "total_count": 102 if problem == "count" else 101,
                "artifacts": [
                    {
                        "id": 1 if problem == "duplicate" else 101,
                        "workflow_run": {"id": 99 if problem == "wrong_identity" else 10},
                    }
                ],
            }
        rows = [{"id": i, "workflow_run": {"id": 10}} for i in range(1, 101)]
        return {"total_count": 101, "artifacts": rows[:99] if problem == "short" else rows}

    with pytest.raises((history.HistoryPreparationError, RuntimeError)):
        history.list_revision_workflow_artifacts(
            "Living-Proof-Labs",
            "demo",
            "token",
            revision_workflow=".github/workflows/revision.yml",
            default_branch="main",
            json_fetcher=fetch,
        )


def test_list_revision_workflow_artifacts_distinguishes_empty_and_incomplete_runs():
    workflow = ".github/workflows/revision.yml"

    def fetch(_url: str, _token: str) -> dict[str, Any]:
        return {"total_count": 0, "workflow_runs": []}

    assert (
        history.list_revision_workflow_artifacts(
            "o",
            "r",
            "token",
            revision_workflow=workflow,
            default_branch="main",
            json_fetcher=fetch,
        )
        == []
    )
    with pytest.raises(history.HistoryPreparationError, match="Incomplete"):
        history.list_revision_workflow_artifacts(
            "o",
            "r",
            "token",
            revision_workflow=workflow,
            default_branch="main",
            json_fetcher=lambda *_a: {"total_count": 1, "workflow_runs": []},
        )


def test_is_trusted_workflow_run_checks_all_fields():
    assert history.is_trusted_workflow_run(
        _trusted_run(repo="living-proof-labs/demo"),
        repo="Living-Proof-Labs/Demo",
        workflow=".github/workflows/revision.yml",
        default_branch="main",
    )
    assert not history.is_trusted_workflow_run(
        None,  # type: ignore[arg-type]
        repo="Living-Proof-Labs/Demo",
        workflow=".github/workflows/revision.yml",
        default_branch="main",
    )
    with pytest.raises(history.HistoryPreparationError, match="not a string"):
        history.is_trusted_workflow_run(
            _trusted_run(),
            repo="Living-Proof-Labs/Demo",
            workflow=".github/workflows/revision.yml",
            default_branch="main",
            allowed_events="workflow_dispatch",  # type: ignore[arg-type]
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


@pytest.mark.parametrize("provider", ["explicit", "scoped", "injected"])
def test_prepare_history_overlays_highest_revision_and_verifies_output(
    tmp_path, monkeypatch, provider
):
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
    seen: list[str] = []

    def scoped(_owner, _repo, _token, **kwargs):
        assert kwargs["revision_workflow"] == ".github/workflows/revision.yml"
        assert kwargs["default_branch"] == "main"
        assert kwargs["revision_events"] == ("workflow_dispatch",)
        seen.append("scoped")
        return artifacts

    def injected(_owner, _repo, _token):
        seen.append("injected")
        return artifacts

    def forbidden(*_args, **_kwargs):
        raise AssertionError("repository-wide artifact scan")

    monkeypatch.setattr(history, "list_repository_artifacts", forbidden)
    monkeypatch.setattr(history, "list_revision_workflow_artifacts", scoped)
    result = history.prepare_history(
        output,
        repo="Living-Proof-Labs/demo",
        default_branch="main",
        revision_workflow=".github/workflows/revision.yml",
        loader=loader,
        artifacts=artifacts if provider == "explicit" else None,
        artifact_lister=injected if provider == "injected" else None,
        run_fetcher=lambda _o, _r, _rid, _t: _trusted_run(),
        zip_fetcher=lambda _o, _r, aid, _t: zips[aid],
        revision_validator=lambda base, winner: base.id == winner.id,
    )
    assert seen == ([] if provider == "explicit" else [provider])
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
    index = json.loads((output / "index.json").read_text(encoding="utf-8"))
    assert index["source"] == {"kind": "github-actions-artifacts", "location": "o/r"}
    assert index["limit"] == 20
    assert index["more_available"] is False
    assert_conforms(output)


def test_find_revision_candidates_skips_expired_without_fetching_run():
    run_id = "0193a8f0-0000-7000-8000-000000000001"
    fetched: list[int] = []
    found = history.find_revision_candidates(
        run_id,
        [
            {
                "id": 9,
                "name": f"livingproof-results-{run_id}-r2",
                "expired": True,
                "workflow_run": {"id": 99},
            }
        ],
        repo="o/r",
        default_branch="main",
        revision_workflow=".github/workflows/revision.yml",
        run_fetcher=lambda _o, _r, rid, _t: fetched.append(rid) or _trusted_run(repo="o/r"),
    )
    assert found == []
    assert fetched == []


def test_overlay_revisions_guards_symlinks_paired_without_workflow_and_parent_mkdir(tmp_path):
    store, id_a, folder_a1 = _make_run_store(tmp_path, "guard")
    dangling = tmp_path / "dangling-out"
    dangling.symlink_to(tmp_path / "does-not-exist")
    with pytest.raises(history.HistoryPreparationError, match="already exists"):
        history.prepare_history(dangling, repo="o/r")
    with pytest.raises(history.HistoryPreparationError, match="new output directory"):
        history.overlay_revisions(store, dangling, repo="o/r")

    with pytest.raises(history.HistoryPreparationError, match="requires revision_workflow"):
        history.overlay_revisions(
            store, tmp_path / "out-paired", repo="o/r", paired_artifact_prefix="paired-"
        )

    pred_a1 = hashlib.sha256((folder_a1 / "run.json").read_bytes()).hexdigest()
    store_a2, _, _ = _make_run_store(
        tmp_path, "guard-r2", run_id=id_a, revision=2, predecessor_sha256=pred_a1
    )
    zip_a2 = _zip_store(store_a2)
    nested_parent = tmp_path / "never-created"
    with pytest.raises(history.HistoryPreparationError, match="digest"):
        history.overlay_revisions(
            store,
            nested_parent / "out",
            repo="o/r",
            default_branch="main",
            revision_workflow=".github/workflows/revision.yml",
            artifacts=[
                {
                    "id": 401,
                    "name": f"livingproof-results-{id_a}-r2",
                    "digest": "sha256:" + "f" * 64,
                    "expired": False,
                    "workflow_run": {"id": 40},
                }
            ],
            run_fetcher=lambda *_a: _trusted_run(repo="o/r"),
            zip_fetcher=lambda *_a: zip_a2,
        )
    assert not nested_parent.exists()


def test_overlay_revisions_rejects_mismatched_and_multi_run_archives_and_keeps_r3(tmp_path):
    store_a1, id_a, folder_a1 = _make_run_store(tmp_path, "a1-m", revision=1)
    pred_a1 = hashlib.sha256((folder_a1 / "run.json").read_bytes()).hexdigest()
    store_a2, _, folder_a2 = _make_run_store(
        tmp_path, "a2-m", run_id=id_a, revision=2, predecessor_sha256=pred_a1
    )
    pred_a2 = hashlib.sha256((folder_a2 / "run.json").read_bytes()).hexdigest()
    store_a3, _, _ = _make_run_store(
        tmp_path, "a3-m", run_id=id_a, revision=3, predecessor_sha256=pred_a2
    )
    store_other, id_other, _ = _make_run_store(tmp_path, "other-m")
    zip_a2 = _zip_store(store_a2)

    # Multi-run archive rejected
    multi_buf = io.BytesIO()
    with zipfile.ZipFile(multi_buf, "w") as archive:
        for st in (store_a2, store_other):
            for path in sorted(st.rglob("*")):
                if path.is_file() and path.name != "index.json":
                    archive.write(path, path.relative_to(st).as_posix())
    with pytest.raises(history.HistoryPreparationError, match="must contain exactly"):
        history.overlay_revisions(
            store_a1,
            tmp_path / "out-multi",
            repo="o/r",
            default_branch="main",
            revision_workflow=".github/workflows/revision.yml",
            artifacts=[
                {
                    "id": 501,
                    "name": f"livingproof-results-{id_a}-r2",
                    "expired": False,
                    "workflow_run": {"id": 50},
                }
            ],
            run_fetcher=lambda *_a: _trusted_run(repo="o/r"),
            zip_fetcher=lambda *_a: multi_buf.getvalue(),
        )

    # Manifest revision disagrees with artifact name (r2 manifest advertised as r4)
    with pytest.raises(history.HistoryPreparationError, match="does not match its manifest"):
        history.overlay_revisions(
            store_a1,
            tmp_path / "out-rev-mismatch",
            repo="o/r",
            default_branch="main",
            revision_workflow=".github/workflows/revision.yml",
            artifacts=[
                {
                    "id": 502,
                    "name": f"livingproof-results-{id_a}-r4",
                    "expired": False,
                    "workflow_run": {"id": 50},
                }
            ],
            run_fetcher=lambda *_a: _trusted_run(repo="o/r"),
            zip_fetcher=lambda *_a: zip_a2,
        )

    # Baseline r3 is preserved when only older r2 candidate exists
    res = history.overlay_revisions(
        store_a3,
        tmp_path / "out-keep-r3",
        repo="o/r",
        default_branch="main",
        revision_workflow=".github/workflows/revision.yml",
        artifacts=[
            {
                "id": 503,
                "name": f"livingproof-results-{id_a}-r2",
                "expired": False,
                "workflow_run": {"id": 50},
            }
        ],
        run_fetcher=lambda *_a: _trusted_run(repo="o/r"),
        zip_fetcher=lambda *_a: zip_a2,
    )
    assert res.overlaid_runs == []
    assert res.baseline_runs == [id_a]
    assert id_other != id_a


def test_load_default_branch_history_zip_404_raises_download_error(tmp_path):
    def json_fetcher(url: str, _token: str) -> dict[str, Any]:
        if url.endswith("/repos/o/r"):
            return {"default_branch": "main"}
        if "/actions/workflows?" in url:
            return {
                "workflows": [
                    {"id": 7, "name": "Verify", "path": ".github/workflows/verify-and-report.yml"}
                ]
            }
        if "/workflows/7/runs?" in url:
            return {
                "workflow_runs": [
                    {
                        "id": 1,
                        "status": "completed",
                        "conclusion": "success",
                        "event": "push",
                        "head_branch": "main",
                        "head_repository": {"full_name": "o/r"},
                    }
                ]
            }
        return {
            "artifacts": [
                {
                    "id": 88,
                    "name": "livingproof-results-0193a8f0-0000-7000-8000-000000000001-r1",
                    "expired": False,
                    "size_in_bytes": 100,
                }
            ]
        }

    def zip_404(*_a: str) -> bytes:
        raise FileNotFoundError("gone")

    with pytest.raises(history.HistoryDownloadError, match="artifact 88"):
        history.load_default_branch_history(
            "o/r",
            tmp_path / "out",
            token="t",
            json_fetcher=json_fetcher,
            zip_fetcher=zip_404,
        )


def test_prepare_history_cli_reports_error_on_missing_history(tmp_path, monkeypatch):
    def missing_loader(*_a: Any, **_kw: Any) -> None:
        raise FileNotFoundError("no prior history")

    monkeypatch.setattr(history, "load_default_branch_history", missing_loader)
    res = CliRunner().invoke(
        results_github_actions,
        [
            "prepare-history",
            "--repo",
            "o/r",
            "--output",
            str(tmp_path / "missing-out"),
        ],
    )
    assert res.exit_code != 0
    assert "No default-branch Results history" in res.output


def test_prepare_history_combines_current_results_and_revision_overlay(tmp_path):
    current_store, curr_id, folder_c1 = _make_run_store(tmp_path, "curr-ov")
    pred_c1 = hashlib.sha256((folder_c1 / "run.json").read_bytes()).hexdigest()
    store_c2, _, _ = _make_run_store(
        tmp_path,
        "curr-ov-r2",
        run_id=curr_id,
        revision=2,
        predecessor_sha256=pred_c1,
        extra_evaluator="late-eval",
    )
    zip_c2 = _zip_store(store_c2)

    def missing_loader(*_a: Any, **_kw: Any) -> None:
        raise FileNotFoundError("first push")

    output = tmp_path / "combined-out"
    result = history.prepare_history(
        output,
        repo="o/r",
        current_results=current_store,
        default_branch="main",
        revision_workflow=".github/workflows/revision.yml",
        loader=missing_loader,
        artifacts=[
            {
                "id": 601,
                "name": f"livingproof-results-{curr_id}-r2",
                "digest": _sha256_digest(zip_c2),
                "expired": False,
                "workflow_run": {"id": 60},
            }
        ],
        run_fetcher=lambda *_a: _trusted_run(repo="o/r"),
        zip_fetcher=lambda *_a: zip_c2,
    )
    assert result.source == history.CURRENT_RESULTS
    assert result.overlaid_runs == [curr_id]
    assert result.runs == [curr_id]
    assert_conforms(output)


def test_select_history_results_preserves_more_available_on_cap_merge_and_collision(tmp_path):
    store1, id1, _ = _make_run_store(tmp_path, "ma1")
    time.sleep(0.01)
    store2, id2, _ = _make_run_store(tmp_path, "ma2")
    time.sleep(0.01)
    store3, id3, _ = _make_run_store(tmp_path, "ma3")
    hist_source = {"kind": "github-actions-artifacts", "location": "o/r", "ref": "main"}

    # 1. fallback_results capped from 3 to 2 preserves source, sets limit=2 and more_available=True.
    fallback = tmp_path / "fb-cap"
    save_run(fallback, store1 / "runs" / id1)
    save_run(fallback, store2 / "runs" / id2)
    save_run(fallback, store3 / "runs" / id3)
    rebuild_index(fallback, source=hist_source)

    def missing_loader(*_a: Any, **_kw: Any) -> None:
        raise FileNotFoundError("no prior history")

    fb_sel, fb_src = history.select_history_results(
        "o/r", tmp_path / "work-fb", fallback_results=fallback, limit=2, loader=missing_loader
    )
    assert fb_src == history.FALLBACK_RESULTS
    fb_index = json.loads((fb_sel / "index.json").read_text(encoding="utf-8"))
    assert [e["id"] for e in fb_index["runs"]] == [id2, id3]
    assert (fb_index["limit"], fb_index["more_available"], fb_index["source"]) == (
        2,
        True,
        hist_source,
    )
    assert_conforms(fb_sel)

    # 2. Loaded history with more_available=True (no unlisted run) + colliding current run keeps
    # limit, source, and more_available=True.
    def capped_more_loader(_repo: str, out: Path, **_kw: Any) -> None:
        save_run(out, store1 / "runs" / id1)
        save_run(out, store2 / "runs" / id2)
        rebuild_index(out, limit=2, source=hist_source, more_available=True)

    collide_sel, collide_src = history.select_history_results(
        "o/r",
        tmp_path / "work-collide",
        current_results=store2,
        limit=2,
        loader=capped_more_loader,
    )
    assert collide_src == history.DEFAULT_BRANCH_HISTORY
    c_index = json.loads((collide_sel / "index.json").read_text(encoding="utf-8"))
    assert [e["id"] for e in c_index["runs"]] == [id1, id2]
    assert (c_index["limit"], c_index["more_available"], c_index["source"]) == (
        2,
        True,
        hist_source,
    )
    assert_conforms(collide_sel)

    # 3. Loaded history with limit=1, more_available=False + newer current run evicts old run and
    # records more_available=True while keeping source.
    def one_loader(_repo: str, out: Path, **_kw: Any) -> None:
        save_run(out, store1 / "runs" / id1)
        rebuild_index(out, limit=1, source=hist_source)

    evict_sel, _ = history.select_history_results(
        "o/r", tmp_path / "work-evict", current_results=store2, limit=1, loader=one_loader
    )
    e_index = json.loads((evict_sel / "index.json").read_text(encoding="utf-8"))
    assert [e["id"] for e in e_index["runs"]] == [id2]
    assert (e_index["limit"], e_index["more_available"], e_index["source"]) == (
        1,
        True,
        hist_source,
    )
    assert_conforms(evict_sel)

    # 4. Loaded history with 1 run, limit=2, more_available=False + newer current run stays False.
    nonfull_sel, _ = history.select_history_results(
        "o/r", tmp_path / "work-nonfull", current_results=store2, limit=2, loader=one_loader
    )
    n_index = json.loads((nonfull_sel / "index.json").read_text(encoding="utf-8"))
    assert [e["id"] for e in n_index["runs"]] == [id1, id2]
    assert (n_index["limit"], n_index["more_available"], n_index["source"]) == (
        2,
        False,
        hist_source,
    )
    assert_conforms(nonfull_sel)

    # 5. current_results alone with 3 runs capped to limit=2 records more_available=True.
    curr_sel, curr_src = history.select_history_results(
        "o/r", tmp_path / "work-curr", current_results=fallback, limit=2, loader=missing_loader
    )
    assert curr_src == history.CURRENT_RESULTS
    cur_index = json.loads((curr_sel / "index.json").read_text(encoding="utf-8"))
    assert [e["id"] for e in cur_index["runs"]] == [id2, id3]
    assert (cur_index["limit"], cur_index["more_available"]) == (2, True)
    assert_conforms(curr_sel)

    # 6. Custom loader mismatch (limit=2, more_available=True, caller limit=5) does not raise.
    mismatch_sel, _ = history.select_history_results(
        "o/r",
        tmp_path / "work-mismatch",
        current_results=store2,
        limit=5,
        loader=capped_more_loader,
    )
    m_index = json.loads((mismatch_sel / "index.json").read_text(encoding="utf-8"))
    assert (m_index["limit"], m_index["count"], m_index["more_available"]) == (5, 2, False)
    assert_conforms(mismatch_sel)


def test_prepare_history_and_overlay_revisions_preserve_more_available(tmp_path):
    store1, id1, _ = _make_run_store(tmp_path, "ovma1")
    time.sleep(0.01)
    store2, id2, _ = _make_run_store(tmp_path, "ovma2")
    hist_source = {"kind": "github-actions-artifacts", "location": "o/r", "ref": "main"}

    def capped_loader(_repo: str, out: Path, **_kw: Any) -> None:
        save_run(out, store1 / "runs" / id1)
        save_run(out, store2 / "runs" / id2)
        rebuild_index(out, limit=2, source=hist_source, more_available=True)

    prepared_out = tmp_path / "prepared-ma"
    history.prepare_history(prepared_out, repo="o/r", limit=2, loader=capped_loader)
    prep_index = json.loads((prepared_out / "index.json").read_text(encoding="utf-8"))
    assert [e["id"] for e in prep_index["runs"]] == [id1, id2]
    assert (prep_index["limit"], prep_index["more_available"], prep_index["source"]) == (
        2,
        True,
        hist_source,
    )
    assert_conforms(prepared_out)

    # Direct overlay_revisions call without limit/source preserves incoming descriptor.
    direct_in = tmp_path / "direct-in"
    capped_loader("o/r", direct_in)
    direct_out = tmp_path / "direct-out"
    history.overlay_revisions(direct_in, direct_out, repo="o/r")
    direct_index = json.loads((direct_out / "index.json").read_text(encoding="utf-8"))
    assert (direct_index["limit"], direct_index["more_available"], direct_index["source"]) == (
        2,
        True,
        hist_source,
    )
    assert_conforms(direct_out)


def test_keep_indexed_runs_preserves_omitted_more_available_and_cap_on_loaded(tmp_path):
    store1, id1, _ = _make_run_store(tmp_path, "om1")
    time.sleep(0.01)
    store2, id2, _ = _make_run_store(tmp_path, "om2")
    time.sleep(0.01)
    store3, id3, _ = _make_run_store(tmp_path, "om3")
    hist_source = {"kind": "github-actions-artifacts", "location": "o/r", "ref": "main"}

    # Legacy/custom limit+1 store with more_available omitted from index.json.
    def omitted_more_loader(_repo: str, out: Path, **_kw: Any) -> None:
        save_run(out, store1 / "runs" / id1)
        save_run(out, store2 / "runs" / id2)
        save_run(out, store3 / "runs" / id3)
        rebuild_index(out, limit=2, source=hist_source)
        idx = json.loads((out / "index.json").read_text(encoding="utf-8"))
        idx.pop("more_available", None)
        (out / "index.json").write_text(json.dumps(idx, indent=2) + "\n", encoding="utf-8")

    sel_only, _ = history.select_history_results(
        "o/r", tmp_path / "work-om-only", limit=2, loader=omitted_more_loader
    )
    assert sorted(p.name for p in (sel_only / "runs").iterdir()) == [id2, id3]
    om_idx = json.loads((sel_only / "index.json").read_text(encoding="utf-8"))
    assert (om_idx["limit"], om_idx["more_available"], om_idx["source"]) == (
        2,
        True,
        hist_source,
    )
    assert_conforms(sel_only)

    sel_collide, _ = history.select_history_results(
        "o/r",
        tmp_path / "work-om-collide",
        current_results=store3,
        limit=2,
        loader=omitted_more_loader,
    )
    om_col_idx = json.loads((sel_collide / "index.json").read_text(encoding="utf-8"))
    assert (om_col_idx["limit"], om_col_idx["more_available"], om_col_idx["source"]) == (
        2,
        True,
        hist_source,
    )
    assert_conforms(sel_collide)

    # Direct _cap_runs path when loaded has more runs than caller limit (current_results=None).
    def three_loader(_repo: str, out: Path, **_kw: Any) -> None:
        save_run(out, store1 / "runs" / id1)
        save_run(out, store2 / "runs" / id2)
        save_run(out, store3 / "runs" / id3)
        rebuild_index(out, limit=3, source=hist_source)

    sel_cap, _ = history.select_history_results(
        "o/r", tmp_path / "work-loaded-cap", limit=2, loader=three_loader
    )
    cap_idx = json.loads((sel_cap / "index.json").read_text(encoding="utf-8"))
    assert [e["id"] for e in cap_idx["runs"]] == [id2, id3]
    assert (cap_idx["limit"], cap_idx["more_available"], cap_idx["source"]) == (
        2,
        True,
        hist_source,
    )
    assert_conforms(sel_cap)


def test_read_index_descriptor_edge_cases(tmp_path):
    empty = tmp_path / "empty"
    empty.mkdir()
    assert history._read_index_descriptor(empty) == (None, None, False)

    non_dict = tmp_path / "non-dict"
    non_dict.mkdir()
    (non_dict / "index.json").write_text("[]", encoding="utf-8")
    assert history._read_index_descriptor(non_dict) == (None, None, False)

    bad_fields = tmp_path / "bad-fields"
    bad_fields.mkdir()
    (bad_fields / "index.json").write_text(
        json.dumps({"limit": True, "source": "invalid", "more_available": "yes"}),
        encoding="utf-8",
    )
    assert history._read_index_descriptor(bad_fields) == (None, None, False)

    corrupt = tmp_path / "corrupt"
    corrupt.mkdir()
    (corrupt / "index.json").write_text("{not-json", encoding="utf-8")
    with pytest.raises(history.HistoryPreparationError, match="corrupt"):
        history._read_index_descriptor(corrupt)

    symlink_dir = tmp_path / "symlink"
    symlink_dir.mkdir()
    (symlink_dir / "index.json").symlink_to(bad_fields / "index.json")
    with pytest.raises(history.HistoryPreparationError, match="regular file"):
        history._read_index_descriptor(symlink_dir)
