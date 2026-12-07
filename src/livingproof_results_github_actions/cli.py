# SPDX-License-Identifier: Apache-2.0
"""CLI entry point for livingproof-results-github-actions."""

import os
from pathlib import Path

import click

from livingproof_results_github_actions import __version__, adapter


@click.group(name="results-github-actions")
@click.version_option(version=__version__, prog_name="livingproof-results-github-actions")
def results_github_actions() -> None:
    """Retrieve stored verification results from GitHub Actions artifacts."""


@results_github_actions.command("load")
@click.argument("run_ref")
@click.option(
    "--output",
    "output_dir",
    type=click.Path(path_type=Path, file_okay=False),
    required=True,
    help="Target directory for the materialized canonical results folder.",
)
def load_command(run_ref: str, output_dir: Path) -> None:
    """Download RUN_REF (owner/repo#artifact_id) and materialize OUTPUT."""
    token = os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN") or ""
    try:
        loaded_ids = adapter.load_artifact(run_ref, output_dir, token)
    except (ValueError, RuntimeError) as exc:
        raise click.ClickException(str(exc)) from exc
    for run_id in loaded_ids:
        click.echo(run_id)
