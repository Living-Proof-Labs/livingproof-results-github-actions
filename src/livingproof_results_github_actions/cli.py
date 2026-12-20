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
        "Maximum number of recent distinct runs to list in index.json when --workflow "
        "is set. Candidate artifacts are verified to select each run's latest revision, and "
        "one older distinct run is kept when present to record more_available."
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
