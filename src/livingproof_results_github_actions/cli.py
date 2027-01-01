# SPDX-License-Identifier: Apache-2.0
"""CLI entry point for livingproof-results-github-actions."""

import json
import os
from pathlib import Path

import click
from livingproof_results import DEFAULT_PAGE_LIMIT, MAX_PAGE_LIMIT, StoreUnavailableError

from livingproof_results_github_actions import __version__, adapter


def _resolve_token() -> str:
    return os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN") or ""


@click.group(name="results-github-actions")
@click.version_option(version=__version__, prog_name="livingproof-results-github-actions")
def results_github_actions() -> None:
    """Stage, list, and retrieve verification results using GitHub Actions artifacts."""


@results_github_actions.command("list")
@click.argument("repo_ref")
@click.option(
    "--workflow",
    "-w",
    default=None,
    help="Workflow name, filename (e.g. verify.yml), or ID to list historical run artifacts from.",
)
@click.option(
    "--prefix",
    default=None,
    help="Filter artifacts by name prefix, across every page of the GitHub listing.",
)
@click.option("--include-expired", is_flag=True, help="Include expired artifacts.")
@click.option(
    "--include-pull-requests",
    is_flag=True,
    help="Include pull request runs alongside default-branch runs when --workflow is set.",
)
@click.option(
    "--include-workflow-dispatch",
    is_flag=True,
    help=(
        "Include same-repository workflow_dispatch runs from non-default branches "
        "alongside default-branch runs when --workflow is set."
    ),
)
@click.option(
    "--limit",
    type=int,
    default=DEFAULT_PAGE_LIMIT,
    show_default=True,
    help=f"Maximum number of artifacts to return (1-{MAX_PAGE_LIMIT}).",
)
@click.option(
    "--offset",
    type=int,
    default=0,
    show_default=True,
    help="Zero-based starting offset for pagination.",
)
@click.option("--json", "as_json", is_flag=True, help="Output paginated JSON.")
def list_command(
    repo_ref: str,
    workflow: str | None,
    prefix: str | None,
    include_expired: bool,
    include_pull_requests: bool,
    include_workflow_dispatch: bool,
    limit: int,
    offset: int,
    as_json: bool,
) -> None:
    """List available results artifacts in REPO_REF (owner/repo)."""
    if workflow is None and include_pull_requests:
        raise click.UsageError("--include-pull-requests requires --workflow.")
    if workflow is None and include_workflow_dispatch:
        raise click.UsageError("--include-workflow-dispatch requires --workflow.")
    token = _resolve_token()
    try:
        owner, repo = adapter.parse_owner_repo(repo_ref)
        if workflow is not None:
            page = adapter.list_workflow_artifacts_page(
                owner,
                repo,
                workflow,
                token,
                name_prefix=prefix,
                include_expired=include_expired,
                include_pull_requests=include_pull_requests,
                include_workflow_dispatch=include_workflow_dispatch,
                limit=limit,
                offset=offset,
            )
        else:
            page = adapter.list_artifacts_page(
                owner,
                repo,
                token,
                name_prefix=prefix,
                include_expired=include_expired,
                limit=limit,
                offset=offset,
            )
    except (FileNotFoundError, StoreUnavailableError, ValueError, TypeError, RuntimeError) as exc:
        raise click.ClickException(str(exc)) from exc

    if as_json:
        click.echo(json.dumps(page.to_dict(), indent=2))
    else:
        for item in page.items:
            click.echo(f"{item['run_ref']}\t{item['name']}")


@results_github_actions.command("stage")
@click.option(
    "--source",
    "source_dir",
    type=click.Path(path_type=Path, file_okay=False),
    required=True,
    help="Path to the source canonical results folder.",
)
@click.option(
    "--output",
    "stage_dir",
    type=click.Path(path_type=Path, file_okay=False),
    required=True,
    help="Staging directory path to prepare for artifact upload.",
)
@click.option("--run-id", default=None, help="Stage only a single RUN_ID.")
@click.option(
    "--artifact-name",
    default=None,
    help=(
        "Upload the stage under this artifact name. By default the name is "
        "livingproof-results-<run uuid>-r1, from the staged run's run.json."
    ),
)
@click.option(
    "--github-output",
    "github_output",
    type=click.Path(path_type=Path, dir_okay=False),
    default=None,
    help="Append artifact-name=<name> to this GitHub Actions step output file.",
)
@click.option("--json", "as_json", is_flag=True, help="Output result as JSON.")
def stage_command(
    source_dir: Path,
    stage_dir: Path,
    run_id: str | None,
    artifact_name: str | None,
    github_output: Path | None,
    as_json: bool,
) -> None:
    """Stage canonical results into OUTPUT for GitHub Actions artifact upload.

    Example: results-github-actions stage --source results --output stage --run-id RUN_ID
    """
    try:
        staged, name = adapter.stage_for_upload(
            source_dir, stage_dir, run_id=run_id, artifact_name=artifact_name
        )
        if github_output is not None:
            with github_output.open("a", encoding="utf-8") as handle:
                handle.write(f"artifact-name={name}\n")
    except (FileNotFoundError, ValueError, TypeError, OSError) as exc:
        raise click.ClickException(str(exc)) from exc

    if as_json:
        click.echo(
            json.dumps(
                {
                    "stage": str(staged),
                    "index": str(staged / "index.json"),
                    "artifact_name": name,
                },
                indent=2,
            )
        )
    else:
        click.echo(str(staged))


@results_github_actions.command("load")
@click.argument("target")
@click.option(
    "--workflow",
    "-w",
    default=None,
    help="Workflow name, filename (e.g. verify.yml), or ID when TARGET is owner/repo.",
)
@click.option(
    "--prefix",
    default=None,
    help="Optional artifact name prefix when loading runs from --workflow.",
)
@click.option(
    "--output",
    "output_dir",
    type=click.Path(path_type=Path, file_okay=False),
    required=True,
    help="Target directory for the materialized canonical results folder.",
)
@click.option(
    "--limit",
    type=click.IntRange(min=1),
    default=1,
    show_default=True,
    help=(
        "Maximum number of recent distinct runs to save and list in index.json when --workflow "
        "is set. Candidate artifacts are verified to select each run's latest revision and "
        "check whether an older distinct run exists to record more_available without saving it."
    ),
)
@click.option(
    "--include-pull-requests",
    is_flag=True,
    help="Include pull request runs alongside default-branch runs when --workflow is set.",
)
@click.option(
    "--include-workflow-dispatch",
    is_flag=True,
    help=(
        "Include same-repository workflow_dispatch runs from non-default branches "
        "alongside default-branch runs when --workflow is set."
    ),
)
@click.option("--json", "as_json", is_flag=True, help="Output index path and run metadata as JSON.")
def load_command(
    target: str,
    workflow: str | None,
    prefix: str | None,
    output_dir: Path,
    limit: int,
    include_pull_requests: bool,
    include_workflow_dispatch: bool,
    as_json: bool,
) -> None:
    """Download TARGET (owner/repo#artifact_id, or owner/repo with --workflow) into OUTPUT."""
    if workflow is None and include_pull_requests:
        raise click.UsageError("--include-pull-requests requires --workflow.")
    if workflow is None and include_workflow_dispatch:
        raise click.UsageError("--include-workflow-dispatch requires --workflow.")
    token = _resolve_token()
    try:
        if workflow is not None:
            owner, repo = adapter.parse_owner_repo(target)
            result = adapter.load_workflow_artifact(
                owner,
                repo,
                workflow,
                output_dir,
                token,
                name_prefix=prefix,
                include_pull_requests=include_pull_requests,
                include_workflow_dispatch=include_workflow_dispatch,
                limit=limit,
                notify_legacy=lambda message: click.echo(message, err=True),
            )
        else:
            result = adapter.load_artifact(target, output_dir, token)
    except (OSError, StoreUnavailableError, ValueError, TypeError, RuntimeError) as exc:
        raise click.ClickException(str(exc)) from exc

    if as_json:
        click.echo(json.dumps(result, indent=2))
    else:
        click.echo(result["index"])


@results_github_actions.command("prepare-history")
@click.option(
    "--repo",
    required=True,
    help="GitHub repository (owner/repo) owning the saved Results artifacts.",
)
@click.option(
    "--output",
    "output_dir",
    type=click.Path(path_type=Path, file_okay=False),
    required=True,
    help="New output directory for the prepared canonical Results folder.",
)
@click.option(
    "--fallback-results",
    default="",
    help=(
        "Optional saved Results directory used only when no default-branch history exists yet. "
        "Empty or non-existent paths count as no fallback."
    ),
)
@click.option(
    "--current-results",
    default="",
    help=(
        "Optional saved Results directory from the current run. Merged into completed "
        "default-branch history (winning on repeated run IDs) or used alone when no history "
        "exists yet. Fails if the path does not exist or holds no saved runs."
    ),
)
@click.option(
    "--history-workflow",
    default="verify-and-report.yml",
    show_default=True,
    help="Workflow filename whose saved Results artifacts form the default-branch history.",
)
@click.option(
    "--results-prefix",
    default="livingproof-results-",
    show_default=True,
    help="Artifact name prefix of saved Results artifacts in the history.",
)
@click.option(
    "--limit",
    type=click.IntRange(1, 20),
    default=20,
    show_default=True,
    help="Maximum number of recent distinct runs to keep in the prepared history (1-20).",
)
@click.option(
    "--revision-workflow",
    default="",
    help=(
        "Optional workflow file path (for example .github/workflows/revision.yml) trusted "
        "to publish higher-revision (r2+) Results artifacts on the default branch."
    ),
)
@click.option(
    "--revision-event",
    "revision_events",
    multiple=True,
    help="Allowed workflow event for --revision-workflow (repeatable; defaults to workflow_dispatch).",
)
@click.option(
    "--paired-artifact-prefix",
    default="",
    help=(
        "Optional companion artifact prefix required alongside each overlaid r2+ artifact "
        "on the same workflow run."
    ),
)
@click.option(
    "--github-output",
    "github_output",
    type=click.Path(path_type=Path, dir_okay=False),
    default=None,
    help="Append runs=<count>, source=<source>, and overlaid=<count> to this output file.",
)
@click.option("--json", "as_json", is_flag=True, help="Output result metadata as JSON.")
def prepare_history_command(
    repo: str,
    output_dir: Path,
    fallback_results: str,
    current_results: str,
    history_workflow: str,
    results_prefix: str,
    limit: int,
    revision_workflow: str,
    revision_events: tuple[str, ...],
    paired_artifact_prefix: str,
    github_output: Path | None,
    as_json: bool,
) -> None:
    """Prepare a verified multi-run Results history with optional revision overlay.

    Reads GH_TOKEN or GITHUB_TOKEN for GitHub Actions API calls and never logs it.

    Example: results-github-actions prepare-history --repo owner/repo --output history
    """
    from livingproof_results_github_actions import history

    token = _resolve_token()
    fallback = Path(fallback_results) if fallback_results.strip() else None
    current = Path(current_results) if current_results.strip() else None
    events = revision_events or history.DEFAULT_REVISION_EVENTS
    try:
        result = history.prepare_history(
            output_dir,
            repo=repo,
            token=token,
            fallback_results=fallback,
            current_results=current,
            history_workflow=history_workflow,
            results_prefix=results_prefix,
            limit=limit,
            revision_workflow=revision_workflow,
            revision_events=events,
            paired_artifact_prefix=paired_artifact_prefix,
            notify_legacy=lambda message: click.echo(message, err=True),
        )
        if github_output is not None:
            with github_output.open("a", encoding="utf-8") as handle:
                handle.write(
                    f"runs={result.count}\n"
                    f"source={result.source}\n"
                    f"overlaid={len(result.overlaid_runs)}\n"
                )
    except (OSError, StoreUnavailableError, ValueError, TypeError, RuntimeError) as exc:
        raise click.ClickException(str(exc)) from exc

    if as_json:
        click.echo(json.dumps(result.to_dict(), indent=2))
    else:
        click.echo(
            f"Prepared history for {result.count} run(s) from {result.source} "
            f"({len(result.overlaid_runs)} overlaid) at {output_dir}."
        )


@results_github_actions.command("export-junit")
@click.option(
    "--run",
    "run_folders",
    type=click.Path(path_type=Path, file_okay=False),
    multiple=True,
    help="Individual verified run folder from the current execution (repeatable).",
)
@click.option(
    "--runs-dir",
    type=click.Path(path_type=Path, file_okay=False),
    default=None,
    help="Directory containing immediate child run folders from the current execution.",
)
@click.option(
    "--results-dir",
    type=click.Path(path_type=Path, file_okay=False),
    default=None,
    help="Canonical results directory containing runs/ from the current execution.",
)
@click.option(
    "--planned",
    "planned_path",
    type=click.Path(path_type=Path, dir_okay=False),
    default=None,
    help="Optional JSON file listing planned scenario trials.",
)
@click.option(
    "--out",
    "output_path",
    type=click.Path(path_type=Path, dir_okay=False),
    required=True,
    help="Destination path for the exported JUnit XML report.",
)
@click.option(
    "--suite-name",
    default="livingproof-scenarios",
    show_default=True,
    help="Name attribute for the JUnit testsuite element.",
)
@click.option(
    "--report-base-url",
    default=None,
    help="Optional base HTTP(S) URL used to build run-specific report_url links.",
)
@click.option(
    "--summary-file",
    type=click.Path(path_type=Path, dir_okay=False),
    default=None,
    help="Optional Markdown file (such as GITHUB_STEP_SUMMARY) to append a concise summary to.",
)
@click.option(
    "--artifact-name",
    default=None,
    help="Optional uploaded JUnit XML artifact name to include in the Markdown summary.",
)
@click.option(
    "--check-url",
    default=None,
    help="Optional GitHub Check run URL to include in the Markdown summary.",
)
@click.option(
    "--github-output",
    "github_output",
    type=click.Path(path_type=Path, dir_okay=False),
    default=None,
    help="Append output, exists, and summary counts to this GitHub Actions step output file.",
)
@click.option("--json", "as_json", is_flag=True, help="Output summary counts as JSON.")
def export_junit_command(
    run_folders: tuple[Path, ...],
    runs_dir: Path | None,
    results_dir: Path | None,
    planned_path: Path | None,
    output_path: Path,
    suite_name: str,
    report_base_url: str | None,
    summary_file: Path | None,
    artifact_name: str | None,
    check_url: str | None,
    github_output: Path | None,
    as_json: bool,
) -> None:
    """Export verified run folders from this execution as JUnit XML.

    Delegates verification, correlation keys, and XML rendering to livingproof-results
    without reading index.json, regrading runs, or modifying saved evidence.

    Example: results-github-actions export-junit --results-dir results --out artifacts/scenarios.xml
    """
    from livingproof_results_github_actions import junit as junit_wrapper

    if not run_folders and runs_dir is None and results_dir is None and planned_path is None:
        raise click.UsageError(
            "Provide at least one of --run, --runs-dir, --results-dir, or --planned. "
            "Example: livingproof-results-github-actions export-junit "
            "--results-dir results --out artifacts/scenarios.xml"
        )
    try:
        if github_output is not None:
            output_str = str(output_path)
            if "\n" in output_str or "\r" in output_str:
                raise ValueError(
                    "--out must not contain newline characters when --github-output is set."
                )
        report = junit_wrapper.export_junit_report(
            output_path,
            run_folders=run_folders,
            runs_dir=runs_dir,
            results_dir=results_dir,
            planned_path=planned_path,
            suite_name=suite_name,
            report_base_url=report_base_url,
        )
        if summary_file is not None:
            junit_wrapper.write_step_summary(
                summary_file,
                report,
                artifact_name=artifact_name,
                check_url=check_url,
            )
        if github_output is not None:
            with github_output.open("a", encoding="utf-8") as handle:
                handle.write(
                    f"output={output_path}\n"
                    "exists=true\n"
                    f"tests={report.tests}\n"
                    f"passed={report.passed}\n"
                    f"failures={report.failures}\n"
                    f"errors={report.errors}\n"
                    f"skipped={report.skipped}\n"
                    f"time_s={report.time_s:.3f}\n"
                )
    except (OSError, ValueError, TypeError, json.JSONDecodeError) as exc:
        raise click.ClickException(str(exc)) from exc

    if as_json:
        click.echo(json.dumps(report.summary_dict(output=output_path), indent=2))
    else:
        click.echo(str(output_path))
