# SPDX-License-Identifier: Apache-2.0
"""Thin GitHub Actions wrapper over ``livingproof_results.junit``.

All run verification, outcome mapping, XML escaping, and planned-trial matching live in
``livingproof_results.junit``. This module adds canonical ``--results-dir`` discovery and
bounded, escaped Markdown formatting for ``GITHUB_STEP_SUMMARY``.
"""

from __future__ import annotations

import html
import re
from collections.abc import Iterable
from pathlib import Path
from urllib.parse import urlsplit

from livingproof_results import (
    DEFAULT_SUITE_NAME,
    JUnitReport,
    JUnitTestCase,
    collect_run_folders,
    load_planned_trials,
    write_junit,
)

MAX_SUMMARY_ROWS = 50
MAX_CELL_CHARS = 140
_CONTROL_CHARS = re.compile(r"[\x00-\x1f\x7f]")
_BACKTICK_RUN = re.compile(r"`+")
_UNSAFE_URL_CHARS = frozenset(("<", ">", "(", ")", "[", "]", "`", "\\", '"', "'"))
_OUTCOME_LABELS = {
    "passed": "PASS",
    "failure": "FAIL",
    "error": "ERROR",
    "skipped": "SKIPPED",
}


def _safe_http_url(url: str | None) -> str | None:
    """Return ``url`` only if it is an http(s) URL safe to place in a Markdown link."""
    if not isinstance(url, str):
        return None
    cleaned = url.strip()
    if not cleaned or _CONTROL_CHARS.search(cleaned):
        return None
    if any(ch.isspace() or ch in _UNSAFE_URL_CHARS for ch in cleaned):
        return None
    parsed = urlsplit(cleaned)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        return None
    if parsed.username is not None or parsed.password is not None:
        return None
    return cleaned


def _md_cell(value: object, *, max_chars: int = MAX_CELL_CHARS) -> str:
    """Escape HTML and Markdown syntax for a single table cell or heading, bounding length first."""
    text = _CONTROL_CHARS.sub(" ", str(value))
    text = " ".join(text.split())
    if len(text) > max_chars:
        text = text[: max_chars - 1].rstrip() + "…"
    escaped = html.escape(text, quote=False)
    for char in ("\\", "|", "`", "[", "]"):
        escaped = escaped.replace(char, f"\\{char}")
    return escaped


def _md_code_span(value: object, *, max_chars: int = 160) -> str:
    """Render ``value`` inside a CommonMark inline code span safe against backtick breakouts."""
    text = _CONTROL_CHARS.sub(" ", str(value))
    text = " ".join(text.split())
    if len(text) > max_chars:
        text = text[: max_chars - 1].rstrip() + "…"
    longest = max((len(match.group(0)) for match in _BACKTICK_RUN.finditer(text)), default=0)
    fence = "`" * (longest + 1)
    if text.startswith("`") or text.endswith("`") or (text.startswith(" ") and text.endswith(" ")):
        return f"{fence} {text} {fence}"
    return f"{fence}{text}{fence}"


def _scenario_label(case: JUnitTestCase) -> str:
    props = dict(case.properties)
    if "scenario_id" in props:
        return props["scenario_id"]
    classname = case.classname
    return (
        classname.removeprefix("livingproof.")
        if classname.startswith("livingproof.")
        else classname
    )


def collect_results_dir_runs(results_dir: Path) -> list[Path]:
    """Return sorted run folders from ``results_dir/runs`` without reading ``index.json``."""
    root = Path(results_dir)
    if root.is_symlink():
        raise ValueError(
            f"Results directory must not be a symlink: {root}. "
            "Pass the real canonical results directory with --results-dir."
        )
    if not root.exists():
        raise FileNotFoundError(
            f"Results directory does not exist: {root}. "
            "Pass an existing canonical results directory containing runs/."
        )
    if not root.is_dir():
        raise NotADirectoryError(
            f"Results path is not a directory: {root}. "
            "Pass a canonical results directory containing runs/."
        )
    return collect_run_folders(root / "runs")


def export_junit_report(
    output: Path,
    *,
    run_folders: Iterable[Path] = (),
    runs_dir: Path | None = None,
    results_dir: Path | None = None,
    planned_path: Path | None = None,
    suite_name: str = DEFAULT_SUITE_NAME,
    report_base_url: str | None = None,
) -> JUnitReport:
    """Collect run folders from the current execution and write a JUnit XML report."""
    folders: list[Path] = [Path(folder) for folder in run_folders]
    if runs_dir is not None:
        folders.extend(collect_run_folders(Path(runs_dir)))
    if results_dir is not None:
        folders.extend(collect_results_dir_runs(Path(results_dir)))
    planned = load_planned_trials(Path(planned_path)) if planned_path is not None else None
    if not folders and planned is None:
        if runs_dir is not None or results_dir is not None:
            raise ValueError(
                "No run folders were found in the provided directory and no --planned file was given. "
                "Verify the directory contains run folders or pass --planned to report missing trials."
            )
        raise ValueError(
            "Provide at least one of --run, --runs-dir, --results-dir, or --planned. "
            "Example: livingproof-results-github-actions export-junit "
            "--results-dir results --out artifacts/scenarios.xml"
        )
    return write_junit(
        Path(output),
        folders,
        planned=planned,
        suite_name=suite_name,
        report_base_url=report_base_url,
    )


def format_step_summary(
    report: JUnitReport,
    *,
    artifact_name: str | None = None,
    check_url: str | None = None,
) -> str:
    """Render a concise, bounded Markdown job summary for ``GITHUB_STEP_SUMMARY``."""
    lines = [
        f"### Scenario JUnit report: {_md_cell(report.suite_name, max_chars=128)}",
        "",
        (
            f"Tests: {report.tests} | Passed: {report.passed} | Failed: {report.failures} | "
            f"Errors: {report.errors} | Skipped: {report.skipped} | Time: {report.time_s:.3f}s"
        ),
    ]
    safe_check_url = _safe_http_url(check_url)
    if safe_check_url:
        lines.append(f"Check: {safe_check_url}")
    if artifact_name:
        cleaned_artifact = " ".join(_CONTROL_CHARS.sub(" ", artifact_name).split())
        if cleaned_artifact:
            lines.append(f"JUnit XML artifact: {_md_code_span(cleaned_artifact, max_chars=160)}")

    if report.testcases:
        lines.extend(
            [
                "",
                "| Outcome | Scenario | Testcase | Time (s) | Detail | Report |",
                "| --- | --- | --- | ---: | --- | --- |",
            ]
        )
        for case in report.testcases[:MAX_SUMMARY_ROWS]:
            outcome = _md_cell(
                _OUTCOME_LABELS.get(case.outcome, case.outcome.upper()),
                max_chars=24,
            )
            scenario = _md_cell(_scenario_label(case), max_chars=64)
            name = _md_cell(case.name, max_chars=96)
            detail = _md_cell(case.message or "", max_chars=MAX_CELL_CHARS)
            props = dict(case.properties)
            safe_report_url = _safe_http_url(props.get("report_url"))
            report_cell = f"[View]({safe_report_url})" if safe_report_url else ""
            lines.append(
                f"| {outcome} | {scenario} | {name} | {case.time_s:.3f} | {detail} | {report_cell} |"
            )
        remaining = len(report.testcases) - MAX_SUMMARY_ROWS
        if remaining > 0:
            lines.append("")
            lines.append(f"... and {remaining} more testcase(s) in the JUnit XML artifact.")

    lines.extend(
        [
            "",
            "Non-blocking CI test report. Original Results and customer reports remain unchanged.",
            "",
        ]
    )
    return "\n".join(lines)


def write_step_summary(
    summary_path: Path,
    report: JUnitReport,
    *,
    artifact_name: str | None = None,
    check_url: str | None = None,
) -> None:
    """Append the formatted Markdown summary to ``summary_path``."""
    target = Path(summary_path)
    content = format_step_summary(
        report,
        artifact_name=artifact_name,
        check_url=check_url,
    )
    target.parent.mkdir(parents=True, exist_ok=True)
    with target.open("a", encoding="utf-8") as handle:
        handle.write(content)
