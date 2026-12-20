# SPDX-License-Identifier: Apache-2.0
import json
from pathlib import Path
from urllib.error import HTTPError

import pytest
from click.testing import CliRunner
from livingproof_results import StoreUnavailableError, save_run

from conftest import FIXTURE_RUN_ID, FIXTURE_STORE, assert_same_results, make_run, snapshot
from livingproof_results_github_actions import adapter
from livingproof_results_github_actions.cli import results_github_actions


def test_help_lists_subcommands():
    runner = CliRunner()
    res = runner.invoke(results_github_actions, ["--help"])
    assert res.exit_code == 0
    for name in ("list", "stage", "load"):
        assert name in res.output


def test_load_materializes_results_folder_and_returns_index_path(
    tmp_path, monkeypatch, fixture_archive
):
    secret = "ghp_super_secret_token_value"

    def fake_fetch(owner, repo, artifact_id, token):
        assert (owner, repo, artifact_id, token) == ("Living-Proof-Labs", "demo", "42", secret)
        return fixture_archive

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
    assert Path(res.output.strip()) == out_dir / "index.json"
    assert_same_results(out_dir, FIXTURE_STORE)

    json_dir = tmp_path / "json-results"
    json_res = runner.invoke(
        results_github_actions,
        ["load", "Living-Proof-Labs/demo#42", "--output", str(json_dir), "--json"],
        env={"GH_TOKEN": secret},
    )
    assert json_res.exit_code == 0, json_res.output
    assert json.loads(json_res.output) == {
        "index": str(json_dir / "index.json"),
        "runs": [FIXTURE_RUN_ID],
        "manifests": {FIXTURE_RUN_ID: str(json_dir / "runs" / FIXTURE_RUN_ID / "run.json")},
    }


def test_load_reports_a_different_stored_run_with_the_same_id_as_an_error(
    tmp_path, monkeypatch, fixture_archive
):
    other = tmp_path / "other"
    make_run(other, b"not the fixture payload", run_id=FIXTURE_RUN_ID)
    out_dir = tmp_path / "results"
    save_run(out_dir, other)
    before = snapshot(out_dir)

    monkeypatch.setattr(adapter, "download_artifact_zip", lambda *_a: fixture_archive)
    res = CliRunner().invoke(
        results_github_actions,
        ["load", "Living-Proof-Labs/demo#42", "--output", str(out_dir)],
        env={"GH_TOKEN": "tok"},
    )
    assert res.exit_code != 0
    assert "already stored" in res.output
    assert "Traceback" not in res.output
    assert snapshot(out_dir) == before


def test_load_reports_a_missing_artifact_after_retries_without_a_traceback(tmp_path, monkeypatch):
    def always_404(_request, timeout=60):
        raise HTTPError("https://api.github.com/x", 404, "Not Found", {}, None)

    monkeypatch.setattr(adapter, "_open_request", always_404)
    monkeypatch.setattr(adapter, "_sleep", lambda _seconds: None)
    res = CliRunner().invoke(
        results_github_actions,
        ["load", "Living-Proof-Labs/livingproof#16173030083", "--output", str(tmp_path / "out")],
        env={"GH_TOKEN": "secret-tok"},
    )
    assert res.exit_code != 0
    assert "Traceback" not in res.output
    assert "artifact 16173030083" in res.output
    assert "after 6 attempts" in res.output
    assert "secret-tok" not in res.output
    assert not (tmp_path / "out").exists()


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
    make_run(tmp_path / "run", b"cli payload", run_id=FIXTURE_RUN_ID)
    save_run(src_dir, tmp_path / "run")
    stage_dir = tmp_path / "staged"

    stage_res = runner.invoke(
        results_github_actions,
        ["stage", "--source", str(src_dir), "--output", str(stage_dir), "--json"],
    )
    assert stage_res.exit_code == 0, stage_res.output
    assert Path(json.loads(stage_res.output)["index"]).is_file()
    assert snapshot(stage_dir) == snapshot(src_dir)
    assert (stage_dir / "runs" / FIXTURE_RUN_ID / "media" / "evidence.bin").read_bytes() == (
        b"cli payload"
    )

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


def test_list_and_load_with_workflow_cli(tmp_path, monkeypatch):
    from livingproof_results import Page

    def fake_wf_list(owner, repo, workflow, token, **_kwargs):
        assert (owner, repo, workflow, token) == ("Living-Proof-Labs", "demo", "verify.yml", "tok")
        return Page(
            items=[{"run_ref": "Living-Proof-Labs/demo#77", "name": "fixture-results-1"}],
            total=1,
            limit=20,
            offset=0,
        )

    def fake_wf_load(owner, repo, workflow, output_dir, token, **_kwargs):
        assert (owner, repo, workflow, token) == ("Living-Proof-Labs", "demo", "verify.yml", "tok")
        return {
            "index": str(output_dir / "index.json"),
            "runs": [FIXTURE_RUN_ID],
            "manifests": {},
        }

    monkeypatch.setattr(adapter, "list_workflow_artifacts_page", fake_wf_list)
    monkeypatch.setattr(adapter, "load_workflow_artifact", fake_wf_load)

    runner = CliRunner()
    list_res = runner.invoke(
        results_github_actions,
        ["list", "Living-Proof-Labs/demo", "--workflow", "verify.yml"],
        env={"GH_TOKEN": "tok"},
    )
    assert list_res.exit_code == 0, list_res.output
    assert "Living-Proof-Labs/demo#77\tfixture-results-1" in list_res.output

    out_dir = tmp_path / "out"
    load_res = runner.invoke(
        results_github_actions,
        ["load", "Living-Proof-Labs/demo", "--workflow", "verify.yml", "--output", str(out_dir)],
        env={"GH_TOKEN": "tok"},
    )
    assert load_res.exit_code == 0, load_res.output
    assert load_res.output.strip() == str(out_dir / "index.json")


def test_include_pull_requests_cli_defaults_opt_in_and_validation(tmp_path, monkeypatch):
    from livingproof_results import Page

    seen_list_flags: list[bool] = []
    seen_load_flags: list[bool] = []

    def fake_wf_list(owner, repo, workflow, token, **kwargs):
        assert (owner, repo, workflow, token) == ("Living-Proof-Labs", "demo", "verify.yml", "tok")
        seen_list_flags.append(bool(kwargs.get("include_pull_requests")))
        return Page(
            items=[{"run_ref": "Living-Proof-Labs/demo#77", "name": "fixture-results-1"}],
            total=1,
            limit=20,
            offset=0,
        )

    def fake_wf_load(owner, repo, workflow, output_dir, token, **kwargs):
        assert (owner, repo, workflow, token) == ("Living-Proof-Labs", "demo", "verify.yml", "tok")
        seen_load_flags.append(bool(kwargs.get("include_pull_requests")))
        return {
            "index": str(output_dir / "index.json"),
            "runs": [FIXTURE_RUN_ID],
            "manifests": {},
        }

    monkeypatch.setattr(adapter, "list_workflow_artifacts_page", fake_wf_list)
    monkeypatch.setattr(adapter, "load_workflow_artifact", fake_wf_load)

    runner = CliRunner()
    for extra in ([], ["--include-pull-requests"]):
        res_list = runner.invoke(
            results_github_actions,
            ["list", "Living-Proof-Labs/demo", "--workflow", "verify.yml", *extra],
            env={"GH_TOKEN": "tok"},
        )
        assert res_list.exit_code == 0, res_list.output
        res_load = runner.invoke(
            results_github_actions,
            [
                "load",
                "Living-Proof-Labs/demo",
                "--workflow",
                "verify.yml",
                "--output",
                str(tmp_path / f"out-{len(extra)}"),
                *extra,
            ],
            env={"GH_TOKEN": "tok"},
        )
        assert res_load.exit_code == 0, res_load.output

    assert seen_list_flags == [False, True]
    assert seen_load_flags == [False, True]

    bad_list = runner.invoke(
        results_github_actions,
        ["list", "Living-Proof-Labs/demo", "--include-pull-requests"],
        env={"GH_TOKEN": "tok"},
    )
    assert bad_list.exit_code != 0
    assert "--include-pull-requests requires --workflow" in bad_list.output

    bad_load = runner.invoke(
        results_github_actions,
        [
            "load",
            "Living-Proof-Labs/demo#77",
            "--include-pull-requests",
            "--output",
            str(tmp_path / "bad"),
        ],
        env={"GH_TOKEN": "tok"},
    )
    assert bad_load.exit_code != 0
    assert "--include-pull-requests requires --workflow" in bad_load.output


def test_include_workflow_dispatch_cli_defaults_opt_in_and_validation(tmp_path, monkeypatch):
    from livingproof_results import Page

    seen_list_flags: list[tuple[bool, bool]] = []
    seen_load_flags: list[tuple[bool, bool]] = []

    def fake_wf_list(owner, repo, workflow, token, **kwargs):
        assert (owner, repo, workflow, token) == (
            "Living-Proof-Labs",
            "demo",
            "scenarios.yml",
            "tok",
        )
        seen_list_flags.append(
            (
                bool(kwargs.get("include_pull_requests")),
                bool(kwargs.get("include_workflow_dispatch")),
            )
        )
        return Page(
            items=[{"run_ref": "Living-Proof-Labs/demo#77", "name": "fixture-results-1"}],
            total=1,
            limit=20,
            offset=0,
        )

    def fake_wf_load(owner, repo, workflow, output_dir, token, **kwargs):
        assert (owner, repo, workflow, token) == (
            "Living-Proof-Labs",
            "demo",
            "scenarios.yml",
            "tok",
        )
        seen_load_flags.append(
            (
                bool(kwargs.get("include_pull_requests")),
                bool(kwargs.get("include_workflow_dispatch")),
            )
        )
        return {
            "index": str(output_dir / "index.json"),
            "runs": [FIXTURE_RUN_ID],
            "manifests": {},
        }

    monkeypatch.setattr(adapter, "list_workflow_artifacts_page", fake_wf_list)
    monkeypatch.setattr(adapter, "load_workflow_artifact", fake_wf_load)

    runner = CliRunner()
    for extra in (
        [],
        ["--include-workflow-dispatch"],
        ["--include-pull-requests", "--include-workflow-dispatch"],
    ):
        res_list = runner.invoke(
            results_github_actions,
            ["list", "Living-Proof-Labs/demo", "--workflow", "scenarios.yml", *extra],
            env={"GH_TOKEN": "tok"},
        )
        assert res_list.exit_code == 0, res_list.output
        res_load = runner.invoke(
            results_github_actions,
            [
                "load",
                "Living-Proof-Labs/demo",
                "--workflow",
                "scenarios.yml",
                "--output",
                str(tmp_path / f"out-{len(extra)}"),
                *extra,
            ],
            env={"GH_TOKEN": "tok"},
        )
        assert res_load.exit_code == 0, res_load.output

    assert seen_list_flags == [(False, False), (False, True), (True, True)]
    assert seen_load_flags == [(False, False), (False, True), (True, True)]

    bad_list = runner.invoke(
        results_github_actions,
        ["list", "Living-Proof-Labs/demo", "--include-workflow-dispatch"],
        env={"GH_TOKEN": "tok"},
    )
    assert bad_list.exit_code != 0
    assert "--include-workflow-dispatch requires --workflow" in bad_list.output

    bad_load = runner.invoke(
        results_github_actions,
        [
            "load",
            "Living-Proof-Labs/demo#77",
            "--include-workflow-dispatch",
            "--output",
            str(tmp_path / "bad"),
        ],
        env={"GH_TOKEN": "tok"},
    )
    assert bad_load.exit_code != 0
    assert "--include-workflow-dispatch requires --workflow" in bad_load.output


@pytest.mark.parametrize(
    ("corrupt", "message"),
    [
        ("{not json", "not valid JSON"),
        (json.dumps({"id": FIXTURE_RUN_ID, "outcome": "PASS"}), "failed verification"),
    ],
    ids=["invalid-json", "schema-invalid"],
)
def test_stage_refuses_a_corrupt_source_run_json_cleanly(tmp_path, corrupt, message):
    source = tmp_path / "source"
    make_run(tmp_path / "run", b"payload", run_id=FIXTURE_RUN_ID)
    save_run(source, tmp_path / "run")
    (source / "runs" / FIXTURE_RUN_ID / "run.json").write_text(corrupt, encoding="utf-8")
    before = snapshot(source)

    stage_dir = tmp_path / "stage"
    res = CliRunner().invoke(
        results_github_actions, ["stage", "--source", str(source), "--output", str(stage_dir)]
    )
    assert res.exit_code == 1
    assert isinstance(res.exception, SystemExit)
    assert "Traceback" not in res.output
    assert res.output.startswith("Error: ")
    assert message in res.output
    assert not stage_dir.exists()
    assert snapshot(source) == before


def _drop_role(manifest: dict, role: str) -> None:
    manifest["artifacts"][0]["role"] = role


def _add_unknown_key(manifest: dict, _role: str) -> None:
    manifest["x_unknown"] = "extra"


@pytest.mark.parametrize(
    ("edit", "value", "message"),
    [
        (_drop_role, "image", "'image' is not valid"),
        (_drop_role, "log", "'log' is not valid"),
        (_drop_role, "trial", "'trial' is not valid"),
        (_add_unknown_key, "", "'x_unknown' was unexpected"),
    ],
    ids=["role-image", "role-log", "role-trial", "unknown-run-json-key"],
)
def test_stage_refuses_run_folders_that_results_2_accepted(tmp_path, edit, value, message):
    source = tmp_path / "source"
    make_run(tmp_path / "run", b"payload", run_id=FIXTURE_RUN_ID)
    save_run(source, tmp_path / "run")
    run_json = source / "runs" / FIXTURE_RUN_ID / "run.json"
    manifest = json.loads(run_json.read_text(encoding="utf-8"))
    edit(manifest, value)
    run_json.write_text(json.dumps(manifest), encoding="utf-8")
    before = snapshot(source)

    stage_dir = tmp_path / "stage"
    res = CliRunner().invoke(
        results_github_actions, ["stage", "--source", str(source), "--output", str(stage_dir)]
    )
    assert res.exit_code == 1, res.output
    assert "Traceback" not in res.output
    assert "failed verification" in res.output
    assert message in res.output
    assert not stage_dir.exists()
    assert snapshot(source) == before


def test_stage_names_the_archive_after_the_run_uuid_and_writes_the_step_output(tmp_path):
    github_output = tmp_path / "github-output"
    github_output.write_text("stage-dir=earlier\n", encoding="utf-8")
    res = CliRunner().invoke(
        results_github_actions,
        [
            "stage",
            "--source",
            str(FIXTURE_STORE),
            "--output",
            str(tmp_path / "stage"),
            "--github-output",
            str(github_output),
            "--json",
        ],
    )
    assert res.exit_code == 0, res.output
    expected = f"livingproof-results-{FIXTURE_RUN_ID}-r1"
    assert json.loads(res.output)["artifact_name"] == expected
    assert (
        github_output.read_text(encoding="utf-8")
        == f"stage-dir=earlier\nartifact-name={expected}\n"
    )


def test_stage_keeps_a_caller_supplied_artifact_name(tmp_path):
    github_output = tmp_path / "github-output"
    res = CliRunner().invoke(
        results_github_actions,
        [
            "stage",
            "--source",
            str(FIXTURE_STORE),
            "--output",
            str(tmp_path / "stage"),
            "--artifact-name",
            "livingproof-results-123-1",
            "--github-output",
            str(github_output),
        ],
    )
    assert res.exit_code == 0, res.output
    assert github_output.read_text(encoding="utf-8") == "artifact-name=livingproof-results-123-1\n"


def test_stage_without_an_override_refuses_a_source_with_several_runs(tmp_path):
    source = tmp_path / "source"
    for label, run_id in (("a", "0193a8f0-0000-7000-8000-00000000000a"), ("b", FIXTURE_RUN_ID)):
        make_run(tmp_path / label, label.encode(), run_id=run_id)
        save_run(source, tmp_path / label)
    github_output = tmp_path / "github-output"
    stage_dir = tmp_path / "stage"
    res = CliRunner().invoke(
        results_github_actions,
        [
            "stage",
            "--source",
            str(source),
            "--output",
            str(stage_dir),
            "--github-output",
            str(github_output),
        ],
    )
    assert res.exit_code == 1
    assert "Traceback" not in res.output
    assert "--run-id" in res.output
    assert "--artifact-name" in res.output
    assert not stage_dir.exists()
    assert not github_output.exists()


def test_stage_accepts_run_provenance_from_verifier_20_12(tmp_path):
    """Verifier 20.12.0 records robot version and entry point and livingproof packages."""
    source = tmp_path / "source"
    make_run(tmp_path / "run", b"payload", run_id=FIXTURE_RUN_ID)
    save_run(source, tmp_path / "run")
    run_json = source / "runs" / FIXTURE_RUN_ID / "run.json"
    manifest = json.loads(run_json.read_text(encoding="utf-8"))
    manifest["provenance"] = {
        "robot": {
            "name": "g1",
            "distribution": "livingproof-unitree-g1",
            "version": "5.0.15",
            "entry_point": "lpl_g1.robot:make_robot",
        },
        "packages": [
            {"distribution": "livingproof-unitree-g1", "version": "5.0.15", "source": "image"},
            {"distribution": "livingproof-verifier", "version": "20.12.0", "source": "image"},
        ],
    }
    run_json.write_text(json.dumps(manifest), encoding="utf-8")

    stage_dir = tmp_path / "stage"
    res = CliRunner().invoke(
        results_github_actions, ["stage", "--source", str(source), "--output", str(stage_dir)]
    )
    assert res.exit_code == 0, res.output
    staged = json.loads(
        (stage_dir / "runs" / FIXTURE_RUN_ID / "run.json").read_text(encoding="utf-8")
    )
    assert staged["provenance"] == manifest["provenance"]
