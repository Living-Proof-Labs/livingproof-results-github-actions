# SPDX-License-Identifier: Apache-2.0
import json
import zipfile
from io import BytesIO

from click.testing import CliRunner

from livingproof_results_github_actions import adapter
from livingproof_results_github_actions.cli import results_github_actions

FIXTURE_RUN_ID = "0193a8f0-0000-7000-8000-000000000001"


def _artifact_zip_bytes() -> bytes:
    buf = BytesIO()
    with zipfile.ZipFile(buf, "w") as archive:
        archive.writestr(
            f"runs/{FIXTURE_RUN_ID}.json",
            json.dumps(
                {
                    "id": FIXTURE_RUN_ID,
                    "timestamp": "2026-12-07T06:00:00Z",
                    "scenario": "hallway-walk",
                    "outcome": "PASS",
                }
            ),
        )
    return buf.getvalue()


def test_help_lists_load_subcommand():
    runner = CliRunner()
    res = runner.invoke(results_github_actions, ["--help"])
    assert res.exit_code == 0
    assert "load" in res.output


def test_load_materializes_results_folder_without_logging_token(tmp_path, monkeypatch):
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
    assert res.output.splitlines() == [FIXTURE_RUN_ID]
    assert (out_dir / "runs" / f"{FIXTURE_RUN_ID}.json").is_file()
    index = json.loads((out_dir / "index.json").read_text(encoding="utf-8"))
    assert [entry["id"] for entry in index["runs"]] == [FIXTURE_RUN_ID]


def test_load_missing_token_fails_without_secret_leak(tmp_path):
    runner = CliRunner()
    res = runner.invoke(
        results_github_actions,
        ["load", "Living-Proof-Labs/demo#42", "--output", str(tmp_path / "out")],
        env={"GH_TOKEN": "", "GITHUB_TOKEN": ""},
    )
    assert res.exit_code != 0
    assert "Missing GitHub credentials" in res.output
