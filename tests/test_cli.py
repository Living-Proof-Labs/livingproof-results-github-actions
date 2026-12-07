# SPDX-License-Identifier: Apache-2.0
import json
import zipfile
from io import BytesIO
from pathlib import Path

from click.testing import CliRunner
from livingproof_results import StoreUnavailableError, store

from livingproof_results_github_actions import adapter
from livingproof_results_github_actions.cli import results_github_actions

FIXTURE_RUN_ID = "0193a8f0-0000-7000-8000-000000000001"


def _artifact_zip_bytes() -> bytes:
    buf = BytesIO()
    with zipfile.ZipFile(buf, "w") as archive:
        archive.writestr(
            f"runs/{FIXTURE_RUN_ID}/run.json",
            json.dumps(
                {
                    "id": FIXTURE_RUN_ID,
                    "timestamp": "2026-12-07T06:00:00Z",
                    "scenario": "hallway-walk",
                    "outcome": "PASS",
                }
            ),
        )
        archive.writestr(
            f"runs/{FIXTURE_RUN_ID}/media/camera.mp4",
            b"mp4-bytes",
        )
    return buf.getvalue()


def test_help_lists_subcommands():
    runner = CliRunner()
    res = runner.invoke(results_github_actions, ["--help"])
    assert res.exit_code == 0
    for name in ("list", "stage", "load"):
        assert name in res.output


def test_load_materializes_results_folder_and_returns_index_path(tmp_path, monkeypatch):
    secret = "ghp_super_secret_token_value"
    zip_bytes = _artifact_zip_bytes()

    def fake_fetch(owner, repo, artifact_id, token):
        assert (owner, repo, artifact_id, token) == ("Living-Proof-Labs", "demo", "42", secret)
        return zip_bytes

    monkeypatch.setattr(adapter, "download_artifact_zip", fake_fetch)
    runner = CliRunner()
    out_dir = tmp_path / "results"
    res = runner.invoke(
        results_github_actions,
        ["load", "Living-Proof-Labs/demo#42", "--output", str(out_dir)],
        env={"GH_TOKEN": secret},
    )
    assert res.exit_code == 0, res.output
    assert secret not in res.output
    returned_index = Path(res.output.strip())
    assert returned_index == out_dir / "index.json"
    assert returned_index.is_file()
    assert (out_dir / "runs" / FIXTURE_RUN_ID / "run.json").is_file()
    assert (out_dir / "runs" / FIXTURE_RUN_ID / "media" / "camera.mp4").read_bytes() == b"mp4-bytes"
    index = json.loads(returned_index.read_text(encoding="utf-8"))
    assert [entry["id"] for entry in index["runs"]] == [FIXTURE_RUN_ID]
    run_index = json.loads(
        (out_dir / "runs" / FIXTURE_RUN_ID / "index.json").read_text(encoding="utf-8")
    )
    assert run_index["files"] == ["media/camera.mp4"]


def test_load_missing_token_fails_without_secret_leak(tmp_path):
    runner = CliRunner()
    res = runner.invoke(
        results_github_actions,
        ["load", "Living-Proof-Labs/demo#42", "--output", str(tmp_path / "out")],
        env={"GH_TOKEN": "", "GITHUB_TOKEN": ""},
    )
    assert res.exit_code != 0
    assert "Missing GitHub credentials" in res.output


def test_stage_and_list_cli(tmp_path, monkeypatch):
    runner = CliRunner()
    src_dir = tmp_path / "src-store"
    store.save_run(src_dir, FIXTURE_RUN_ID, {"id": FIXTURE_RUN_ID})
    stage_dir = tmp_path / "staged"

    stage_res = runner.invoke(
        results_github_actions,
        ["stage", "--source", str(src_dir), "--output", str(stage_dir), "--json"],
    )
    assert stage_res.exit_code == 0, stage_res.output
    assert Path(json.loads(stage_res.output)["index"]).is_file()

    def fake_list_page(owner, repo, token, **_kwargs):
        raise StoreUnavailableError(
            "GitHub Actions API temporarily unavailable (HTTP 503); retry later."
        )

    monkeypatch.setattr(adapter, "list_artifacts_page", fake_list_page)
    err_res = runner.invoke(
        results_github_actions,
        ["list", "Living-Proof-Labs/demo"],
        env={"GH_TOKEN": "tok"},
    )
    assert err_res.exit_code != 0
    assert "unavailable" in err_res.output
