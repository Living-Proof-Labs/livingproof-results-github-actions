# SPDX-License-Identifier: Apache-2.0
"""Prepare static report viewer outputs under docs/reports/ for manual builds."""

from __future__ import annotations

import html
import json
import os
import re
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
_UUID_ARTIFACT_RE = re.compile(r"^livingproof-results-([0-9a-f-]{36})-r\d+$")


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
        runs = sorted(
            payload.get("workflow_runs", []),
            key=lambda r: int(r.get("id", 0)),
            reverse=True,
        )
        if runs:
            newest = runs[0]
            if newest.get("status") == "completed":
                conclusion = newest.get("conclusion")
                if conclusion == "success":
                    return newest
                raise RuntimeError(
                    f"history-regression.yml run {newest.get('id')} for {head_sha} "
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
    sections: list[tuple[str, str, dict[str, Any], list[dict[str, Any]] | None, str | None]],
) -> str:
    blocks: list[str] = []
    for title, slug, index_data, listed_items, detail_note in sections:
        runs = index_data.get("runs", [])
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
        note_html = f'    <p class="meta">{html.escape(detail_note)}</p>\n' if detail_note else ""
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
{note_html}    <p>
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
        default_branch = str(
            _github_json(f"https://api.github.com/repos/{repo}", token)["default_branch"]
        )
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

        listed_default_limit2 = json.loads(
            _run_cli(
                "list",
                repo,
                "--workflow",
                "history-regression.yml",
                "--prefix",
                "livingproof-results-",
                "--limit",
                "2",
                "--json",
                env=env,
            )
        )["items"]
        listed_opt_in = json.loads(
            _run_cli(
                "list",
                repo,
                "--workflow",
                "history-regression.yml",
                "--prefix",
                "livingproof-results-",
                "--limit",
                "100",
                "--include-pull-requests",
                "--json",
                env=env,
            )
        )["items"]

        pr_workflow_run_id = pr_run.get("id")
        rev_prefix = f"revision-regression-{pr_workflow_run_id}-"
        listed_revisions = json.loads(
            _run_cli(
                "list",
                repo,
                "--workflow",
                "history-regression.yml",
                "--prefix",
                rev_prefix,
                "--limit",
                "10",
                "--include-pull-requests",
                "--json",
                env=env,
            )
        )["items"]

        if not listed_default:
            raise AssertionError("Expected default-branch runs in default workflow listing")
        expected_limit2 = listed_default[: min(2, len(listed_default))]
        if [item["id"] for item in listed_default_limit2] != [
            item["id"] for item in expected_limit2
        ]:
            raise AssertionError(
                "Expected list --limit 2 to return the top default-branch runs without PR "
                f"crowding; got {listed_default_limit2!r}"
            )
        for item in listed_default:
            event = str(item.get("event", ""))
            if item.get("workflow_run_id") == pr_workflow_run_id:
                raise AssertionError(f"Default listing leaked PR run {pr_workflow_run_id}: {item}")
            if (
                item.get("head_branch") != default_branch
                or event == "merge_group"
                or event.startswith("pull_request")
            ):
                raise AssertionError(f"Default listing included non-default run: {item}")

        pr_items = [
            item for item in listed_opt_in if item.get("workflow_run_id") == pr_workflow_run_id
        ]
        if not pr_items:
            raise AssertionError(
                f"Opt-in listing did not include PR workflow run {pr_workflow_run_id}: "
                f"{listed_opt_in!r}"
            )

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            pr_single_dir = tmp_path / "pr-single"
            default_results = tmp_path / "default-results"
            opt_in_results = tmp_path / "include-pr-results"

            _run_cli(
                "load",
                pr_items[0]["run_ref"],
                "--output",
                str(pr_single_dir),
                env=env,
            )
            pr_single_index = json.loads((pr_single_dir / "index.json").read_text(encoding="utf-8"))
            pr_run_uuids = {entry["id"] for entry in pr_single_index.get("runs", [])}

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

            _run_cli(
                "load",
                repo,
                "--workflow",
                "history-regression.yml",
                "--prefix",
                "livingproof-results-",
                "--limit",
                "100",
                "--include-pull-requests",
                "--output",
                str(opt_in_results),
                env=env,
            )
            _assemble(opt_in_results, REPORTS_DIR / "include-pr")

            rev_limit3_dir = tmp_path / "revisions-limit3"
            rev_limit2_dir = tmp_path / "revisions-limit2"
            _run_cli(
                "load",
                repo,
                "--workflow",
                "history-regression.yml",
                "--prefix",
                rev_prefix,
                "--limit",
                "3",
                "--include-pull-requests",
                "--output",
                str(rev_limit3_dir),
                env=env,
            )
            _run_cli(
                "load",
                repo,
                "--workflow",
                "history-regression.yml",
                "--prefix",
                rev_prefix,
                "--limit",
                "2",
                "--include-pull-requests",
                "--output",
                str(rev_limit2_dir),
                env=env,
            )
            rev_limit3_index = json.loads(
                (rev_limit3_dir / "index.json").read_text(encoding="utf-8")
            )
            rev_limit2_index = json.loads(
                (rev_limit2_dir / "index.json").read_text(encoding="utf-8")
            )
            if (
                rev_limit3_index.get("limit") != 3
                or rev_limit3_index.get("count") != 2
                or rev_limit3_index.get("more_available") is not False
            ):
                raise AssertionError(
                    f"Unexpected limit=3 revision history index: {rev_limit3_index!r}"
                )
            if (
                rev_limit2_index.get("limit") != 2
                or rev_limit2_index.get("count") != 2
                or rev_limit2_index.get("more_available") is not False
            ):
                raise AssertionError(
                    f"Unexpected limit=2 revision history index: {rev_limit2_index!r}"
                )
            rev3_ids = {entry["id"] for entry in rev_limit3_index.get("runs", [])}
            rev2_ids = {entry["id"] for entry in rev_limit2_index.get("runs", [])}
            if rev2_ids != rev3_ids or len(rev2_ids) != 2:
                raise AssertionError(
                    f"Revision history run mismatch between limit=3 ({rev3_ids}) "
                    f"and limit=2 ({rev2_ids})."
                )
            rev_manifests = {
                entry["id"]: json.loads(
                    (rev_limit2_dir / "runs" / entry["id"] / "run.json").read_text(encoding="utf-8")
                )
                for entry in rev_limit2_index.get("runs", [])
            }
            by_rev = {
                manifest.get("revision", 1): (run_id, manifest)
                for run_id, manifest in rev_manifests.items()
            }
            if set(by_rev) != {1, 2}:
                raise AssertionError(
                    f"Expected revisions {{1, 2}}, got {sorted(by_rev, key=str)!r} in "
                    f"{rev_manifests!r}"
                )
            rev2_id, rev2_manifest = by_rev[2]
            rev1_id, _ = by_rev[1]
            if "late-review" not in json.dumps(rev2_manifest.get("evaluators", [])):
                raise AssertionError(
                    f"Expected late-review evaluator in revision 2 manifest for {rev2_id}"
                )
            _assemble(rev_limit2_dir, REPORTS_DIR / "revisions")
            rev_detail_note = (
                f"Loaded A-r2 ({rev2_id}, including late-review) and B-r1 ({rev1_id}) cleanly "
                "across --limit 3 and --limit 2 (more_available: false)."
            )

        default_index = json.loads((REPORTS_DIR / "default/index.json").read_text(encoding="utf-8"))
        opt_in_index = json.loads(
            (REPORTS_DIR / "include-pr/index.json").read_text(encoding="utf-8")
        )
        revisions_index = json.loads(
            (REPORTS_DIR / "revisions/index.json").read_text(encoding="utf-8")
        )
        default_run_ids = {entry["id"] for entry in default_index.get("runs", [])}
        opt_in_run_ids = {entry["id"] for entry in opt_in_index.get("runs", [])}

        listed_pr_uuids = {
            match.group(1)
            for item in listed_opt_in
            if str(item.get("event", "")).startswith("pull_request")
            and (match := _UUID_ARTIFACT_RE.match(str(item.get("name", ""))))
        }
        if not default_run_ids:
            raise AssertionError(
                "Expected at least one loaded default-branch run in default history"
            )
        leaked_pr_runs = (pr_run_uuids | listed_pr_uuids) & default_run_ids
        if leaked_pr_runs:
            raise AssertionError(
                f"Default history leaked pull request run(s) {leaked_pr_runs} into {default_run_ids}"
            )
        if not pr_run_uuids.issubset(opt_in_run_ids):
            raise AssertionError(
                f"Include-PR history missing current PR run {pr_run_uuids}: {opt_in_run_ids}"
            )
        opt_in_listed_ids = {item["id"] for item in listed_opt_in}
        overlapping_default_uuids = {
            match.group(1)
            for item in listed_default
            if item["id"] in opt_in_listed_ids
            and (match := _UUID_ARTIFACT_RE.match(str(item.get("name", ""))))
        }
        if not overlapping_default_uuids.issubset(opt_in_run_ids):
            raise AssertionError(
                f"Include-PR history missing default-branch runs {overlapping_default_uuids}: "
                f"{opt_in_run_ids}"
            )

        html_text = _render_index_html(
            mode_label="Hosted GitHub Actions",
            note=(
                f"Loaded from {repo} workflow history-regression.yml "
                f"(PR head {head_sha[:7]}, workflow run {pr_workflow_run_id})."
            ),
            sections=[
                ("Default history load", "default", default_index, listed_default, None),
                ("Include-PR history load", "include-pr", opt_in_index, listed_opt_in, None),
                (
                    "Revision history load (A-r1, B-r1, Verifier A-r2)",
                    "revisions",
                    revisions_index,
                    listed_revisions,
                    rev_detail_note,
                ),
            ],
        )
        (REPORTS_DIR / "index.html").write_text(html_text, encoding="utf-8")
        return

    _assemble(FIXTURE_STORE, REPORTS_DIR / "default")
    _assemble(FIXTURE_STORE, REPORTS_DIR / "include-pr")
    _assemble(FIXTURE_STORE, REPORTS_DIR / "revisions")
    fixture_default_index = json.loads(
        (REPORTS_DIR / "default/index.json").read_text(encoding="utf-8")
    )
    fixture_opt_in_index = json.loads(
        (REPORTS_DIR / "include-pr/index.json").read_text(encoding="utf-8")
    )
    fixture_revisions_index = json.loads(
        (REPORTS_DIR / "revisions/index.json").read_text(encoding="utf-8")
    )
    html_text = _render_index_html(
        mode_label="Offline fixture demo",
        note="Demo data assembled from local fixtures/local without GitHub Actions API calls.",
        sections=[
            ("Default offline fixture", "default", fixture_default_index, None, None),
            ("Include-PR offline fixture", "include-pr", fixture_opt_in_index, None, None),
            ("Revision history offline fixture", "revisions", fixture_revisions_index, None, None),
        ],
    )
    (REPORTS_DIR / "index.html").write_text(html_text, encoding="utf-8")


if __name__ == "__main__":
    main()
