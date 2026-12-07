# SPDX-License-Identifier: Apache-2.0
import json
import zipfile
from io import BytesIO
from urllib.error import HTTPError, URLError

import pytest
from livingproof_results import StoreUnavailableError, store

from livingproof_results_github_actions import adapter


def test_parse_owner_repo():
    assert adapter.parse_owner_repo("Living-Proof-Labs/demo") == ("Living-Proof-Labs", "demo")
    with pytest.raises(ValueError, match="Invalid repository"):
        adapter.parse_owner_repo("invalid")


def test_parse_run_ref():
    assert adapter.parse_run_ref("Living-Proof-Labs/demo#123") == (
        "Living-Proof-Labs",
        "demo",
        "123",
    )
    assert adapter.parse_run_ref("Living-Proof-Labs/demo/artifacts/456") == (
        "Living-Proof-Labs",
        "demo",
        "456",
    )


@pytest.mark.parametrize("bad_ref", ["", "demo#1", "owner/repo", "owner/repo#0"])
def test_rejects_invalid_run_ref(bad_ref):
    with pytest.raises(ValueError, match="Invalid RUN_REF"):
        adapter.parse_run_ref(bad_ref)


def test_rejects_path_traversal_in_zip(tmp_path):
    buf = BytesIO()
    with zipfile.ZipFile(buf, "w") as archive:
        archive.writestr("../escape.json", "{}")
    with pytest.raises(ValueError, match="Unsafe archive entry path"):
        adapter.materialize_results_zip(buf.getvalue(), tmp_path)


def test_stage_and_materialize_roundtrip_with_payload_files(tmp_path):
    source_dir = tmp_path / "source"
    run_id = "0193a8f0-0000-7000-8000-000000000001"
    store.save_run(source_dir, run_id, {"id": run_id, "outcome": "PASS"})
    media = tmp_path / "cam.mp4"
    media.write_bytes(b"\x00\x01video")
    store.save_file(source_dir, run_id, media, "media/cam.mp4")

    stage_dir = tmp_path / "stage"
    adapter.stage_results(source_dir, stage_dir)
    assert (stage_dir / "index.json").is_file()
    assert (stage_dir / "runs" / run_id / "run.json").is_file()
    assert (stage_dir / "runs" / run_id / "media" / "cam.mp4").read_bytes() == b"\x00\x01video"

    # Zip the staged folder just like actions/upload-artifact does
    buf = BytesIO()
    with zipfile.ZipFile(buf, "w") as archive:
        for path in sorted(stage_dir.rglob("*")):
            if path.is_file():
                archive.write(path, path.relative_to(stage_dir).as_posix())

    restored_dir = tmp_path / "restored"
    result = adapter.load_artifact(
        "Living-Proof-Labs/demo#99",
        restored_dir,
        "token-123",
        fetcher=lambda _o, _r, _a, _t: buf.getvalue(),
    )
    assert result["runs"] == [run_id]
    assert result["index"] == str(restored_dir / "index.json")
    assert (restored_dir / "runs" / run_id / "media" / "cam.mp4").read_bytes() == b"\x00\x01video"
    run_idx = json.loads(
        (restored_dir / "runs" / run_id / "index.json").read_text(encoding="utf-8")
    )
    assert run_idx == {"id": run_id, "run": "run.json", "files": ["media/cam.mp4"]}


def test_list_artifacts_pagination_and_filtering():
    def fake_fetch(_owner, _repo, _token):
        return {
            "artifacts": [
                {"id": 1, "name": "results-a", "expired": False, "size_in_bytes": 10},
                {"id": 2, "name": "other-b", "expired": False, "size_in_bytes": 20},
                {"id": 3, "name": "results-expired", "expired": True, "size_in_bytes": 30},
            ]
        }

    page = adapter.list_artifacts_page(
        "Living-Proof-Labs",
        "demo",
        "tok",
        name_prefix="results-",
        fetcher=fake_fetch,
    )
    assert page.total == 1
    assert page.items[0]["run_ref"] == "Living-Proof-Labs/demo#1"


def test_github_get_maps_transient_errors_to_store_unavailable(monkeypatch):
    def fake_open_503(_req, timeout=60):
        raise HTTPError("https://api.github.com/x", 503, "Service Unavailable", {}, None)

    monkeypatch.setattr(adapter, "_open_request", fake_open_503)
    with pytest.raises(StoreUnavailableError, match="retry later"):
        adapter.download_artifact_zip("o", "r", "1", "secret-tok")

    def fake_open_404(_req, timeout=60):
        raise HTTPError("https://api.github.com/x", 404, "Not Found", {}, None)

    monkeypatch.setattr(adapter, "_open_request", fake_open_404)
    with pytest.raises(FileNotFoundError):
        adapter.download_artifact_zip("o", "r", "1", "secret-tok")

    def fake_open_net(_req, timeout=60):
        raise URLError("connection reset")

    monkeypatch.setattr(adapter, "_open_request", fake_open_net)
    with pytest.raises(StoreUnavailableError, match="unavailable"):
        adapter.download_artifact_zip("o", "r", "1", "secret-tok")


def test_cross_origin_redirect_strips_authorization_header():
    from urllib.request import Request

    handler = adapter._StripAuthOnCrossOriginRedirect()
    req = Request(
        "https://api.github.com/repos/o/r/actions/artifacts/1/zip",
        headers={"Authorization": "Bearer secret-tok"},
    )
    redirected = handler.redirect_request(
        req,
        None,
        302,
        "Found",
        {},
        "https://pipelines.actions.githubusercontent.com/dl?sig=abc",
    )
    assert redirected is not None
    assert "Authorization" not in redirected.headers


def test_list_and_load_workflow_artifacts(tmp_path):
    run_id = "0193a8f0-0000-7000-8000-000000000001"
    buf = BytesIO()
    with zipfile.ZipFile(buf, "w") as archive:
        archive.writestr(f"runs/{run_id}/run.json", json.dumps({"id": run_id, "outcome": "PASS"}))
    zip_bytes = buf.getvalue()

    def fake_json_fetch(url, _token):
        if "/actions/workflows?" in url:
            return {
                "workflows": [
                    {"id": 101, "name": "Verify", "path": ".github/workflows/verify.yml"},
                ]
            }
        if "/actions/workflows/101/runs?" in url:
            return {
                "workflow_runs": [
                    {"id": 2002, "run_number": 12, "head_branch": "main", "head_sha": "abc"},
                    {"id": 2001, "run_number": 11, "head_branch": "main", "head_sha": "def"},
                ]
            }
        if "/actions/runs/2002/artifacts?" in url:
            return {
                "artifacts": [
                    {"id": 502, "name": "fixture-results-2002-1", "expired": False},
                    {"id": 500, "name": "junit-report", "expired": False},
                ]
            }
        if "/actions/runs/2001/artifacts?" in url:
            return {
                "artifacts": [
                    {"id": 501, "name": "fixture-results-2001-1", "expired": False},
                ]
            }
        raise AssertionError(f"Unexpected URL: {url}")

    page = adapter.list_workflow_artifacts_page(
        "Living-Proof-Labs",
        "demo",
        "Verify",
        "tok",
        name_prefix="fixture-results-",
        json_fetcher=fake_json_fetch,
    )
    assert page.total == 2
    assert [item["run_ref"] for item in page.items] == [
        "Living-Proof-Labs/demo#502",
        "Living-Proof-Labs/demo#501",
    ]
    assert page.items[0]["workflow_run_id"] == 2002

    out_dir = tmp_path / "wf-out"
    loaded = adapter.load_workflow_artifact(
        "Living-Proof-Labs",
        "demo",
        "verify.yml",
        out_dir,
        "tok",
        name_prefix="fixture-results-",
        json_fetcher=fake_json_fetch,
        zip_fetcher=lambda o, r, aid, _t: (
            zip_bytes if (o, r, aid) == ("Living-Proof-Labs", "demo", "502") else b""
        ),
    )
    assert loaded["runs"] == [run_id]
    assert loaded["index"] == str(out_dir / "index.json")
