# SPDX-License-Identifier: Apache-2.0
"""Prepare static report viewer outputs under docs/reports/ for manual builds."""

from __future__ import annotations

import html
import json
import os
import shutil
import subprocess
import tempfile
import time
from pathlib import Path
from typing import Any
from urllib.request import Request, urlopen

ROOT = Path(__file__).resolve().parents[2]
REPORTS_DIR = ROOT / "docs/reports"
FIXTURE_STORE = ROOT / "fixtures/local"
REPORTER_BIN = ROOT / ".venv-docs/bin/livingproof-reporter"


def _github_json(url: str, token: str) -> dict[str, Any]:
    req = Request(
        url,
        headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "livingproof-results-github-actions-manual-preview",
        },
    )
    with urlopen(req, timeout=30) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _wait_for_pr_regression_run(repo: str, head_sha: str, token: str) -> dict[str, Any]:
    url = (
        f"https://api.github.com/repos/{repo}/actions/workflows/history-regression.yml/runs"
        f"?head_sha={head_sha}&event=pull_request&per_page=20"
    )
    deadline = time.monotonic() + 240.0
    while True:
        payload = _github_json(url, token)
        runs = payload.get("workflow_runs", [])
        for run in sorted(runs, key=lambda r: int(r.get("id", 0)), reverse=True):
            status = run.get("status")
            conclusion = run.get("conclusion")
            if status == "completed":
                if conclusion == "success":
                    return run
                raise RuntimeError(
                    f"history-regression.yml run {run.get('id')} for {head_sha} "
                    f"finished with conclusion={conclusion!r}"
                )
        if time.monotonic() >= deadline:
            raise TimeoutError(
                f"Timed out waiting for history-regression.yml pull_request run on {head_sha}"
            )
        time.sleep(3.0)


def _run_cli(*args: str, env: dict[str, str] | None = None) -> str:
    proc = subprocess.run(
        [
            "uv",
            "run",
            "--locked",
            "--no-sync",
            "--no-python-downloads",
            "livingproof-results-github-actions",
            *args,
        ],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    return proc.stdout


def _assemble(results_dir: Path, output_dir: Path) -> None:
    subprocess.run(
        [
            str(REPORTER_BIN),
            "assemble",
            "--results-dir",
            str(results_dir),
            "--output",
            str(output_dir),
        ],
        cwd=ROOT,
        check=True,
    )


def _render_index_html(
    *,
    mode_label: str,
    note: str,
    sections: list[tuple[str, dict[str, Any], list[dict[str, Any]] | None]],
) -> str:
    blocks: list[str] = []
    for title, index_data, listed_items in sections:
        runs = index_data.get("runs", [])
        slug = "default" if title.startswith("Default") else "include-pr"
        run_rows = []
        for entry in runs:
            rid = html.escape(str(entry.get("id", "")))
            trial_name = html.escape(str((entry.get("trial") or {}).get("name", "")))
            verdict = html.escape(str(entry.get("verdict", "")))
            started = html.escape(str(entry.get("started_at", "")))
            run_rows.append(
                f"      <tr><td><code>{rid}</code></td><td>{trial_name}</td>"
                f"<td>{verdict}</td><td>{started}</td></tr>"
            )
        rows_html = "\n".join(run_rows) if run_rows else '      <tr><td colspan="4">None</td></tr>'
        list_html = ""
        if listed_items is not None:
            meta_rows = []
            for item in listed_items:
                meta_rows.append(
                    "      <tr>"
                    f"<td><code>{html.escape(str(item.get('name', '')))}</code></td>"
                    f"<td>{html.escape(str(item.get('workflow_run_id', '')))}</td>"
                    f"<td><code>{html.escape(str(item.get('event', '')))}</code></td>"
                    f"<td><code>{html.escape(str(item.get('head_branch', '')))}</code></td>"
                    "</tr>"
                )
            list_html = (
                "    <h3>Listed workflow artifacts</h3>\n"
                "    <table><thead><tr><th>Artifact</th><th>Workflow Run</th>"
                "<th>Event</th><th>Branch</th></tr></thead><tbody>\n"
                + ("\n".join(meta_rows) if meta_rows else '<tr><td colspan="4">None</td></tr>')
                + "\n    </tbody></table>\n"
            )
        blocks.append(
            f"""  <section>
    <h2>{html.escape(title)} ({len(runs)} run(s))</h2>
    <p>
      <a href="{slug}/index.html">Open static viewer</a> ·
      <a href="{slug}/index.json">Open index.json</a>
    </p>
    <table>
      <thead><tr><th>Run ID</th><th>Trial</th><th>Verdict</th><th>Started</th></tr></thead>
      <tbody>
{rows_html}
      </tbody>
    </table>
{list_html}  </section>"""
        )

    return f"""<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>Workflow History Report Preview</title>
  <style>
    body {{ font-family: system-ui, -apple-system, sans-serif; max-width: 60rem; margin: 2rem auto; padding: 0 1.25rem; line-height: 1.5; color: #1f2328; }}
    h1 {{ font-size: 1.5rem; margin-bottom: 0.25rem; }}
    table {{ border-collapse: collapse; width: 100%; margin: 0.75rem 0 1.5rem; font-size: 0.92rem; }}
    th, td {{ border: 1px solid #d0d7de; padding: 0.4rem 0.6rem; text-align: left; }}
    th {{ background: #f6f8fa; }}
    code {{ font-family: ui-monospace, SFMono-Regular, monospace; font-size: 0.88em; }}
    .meta {{ color: #57606a; margin-bottom: 1.5rem; }}
  </style>
</head>
<body>
  <h1>Workflow History Report Preview ({html.escape(mode_label)})</h1>
  <p class="meta">{html.escape(note)}</p>
{"".join(blocks)}
</body>
</html>
"""


def main() -> None:
    if REPORTS_DIR.exists():
        shutil.rmtree(REPORTS_DIR)
    REPORTS_DIR.mkdir(parents=True, exist_ok=True)

    if os.environ.get("LIVINGPROOF_HOSTED_REPORTS") == "1":
        repo = os.environ["GITHUB_REPOSITORY"]
        head_sha = os.environ["PR_HEAD_SHA"]
        token = os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN") or ""
        if not token:
            raise RuntimeError("Missing GH_TOKEN/GITHUB_TOKEN for hosted history preview")

        pr_run = _wait_for_pr_regression_run(repo, head_sha, token)
        env = os.environ.copy()
        env["GH_TOKEN"] = token

        listed_default = json.loads(
            _run_cli(
                "list",
                repo,
                "--workflow",
                "history-regression.yml",
                "--prefix",
                "livingproof-results-",
                "--limit",
                "10",
                "--json",
                env=env,
            )
        )["items"]

        with tempfile.TemporaryDirectory() as tmp:
            default_results = Path(tmp) / "default-results"
            _run_cli(
                "load",
                repo,
                "--workflow",
                "history-regression.yml",
                "--prefix",
                "livingproof-results-",
                "--limit",
                "10",
                "--output",
                str(default_results),
                env=env,
            )
            _assemble(default_results, REPORTS_DIR / "default")

        default_index = json.loads((REPORTS_DIR / "default/index.json").read_text(encoding="utf-8"))
        html_text = _render_index_html(
            mode_label="Hosted GitHub Actions",
            note=(
                f"Loaded from {repo} workflow history-regression.yml "
                f"(PR head {head_sha[:7]}, workflow run {pr_run.get('id')})."
            ),
            sections=[("Default history load", default_index, listed_default)],
        )
        (REPORTS_DIR / "index.html").write_text(html_text, encoding="utf-8")
        return

    _assemble(FIXTURE_STORE, REPORTS_DIR / "default")
    fixture_index = json.loads((REPORTS_DIR / "default/index.json").read_text(encoding="utf-8"))
    html_text = _render_index_html(
        mode_label="Offline fixture demo",
        note="Demo data assembled from local fixtures/local without GitHub Actions API calls.",
        sections=[("Default offline fixture", fixture_index, None)],
    )
    (REPORTS_DIR / "index.html").write_text(html_text, encoding="utf-8")


if __name__ == "__main__":
    main()
