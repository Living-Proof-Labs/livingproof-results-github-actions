# SPDX-License-Identifier: Apache-2.0
"""Tests for the thin GitHub Actions wrapper over livingproof_results.junit."""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path

import pytest
from click.testing import CliRunner

from livingproof_results_github_actions import junit as junit_wrapper
from livingproof_results_github_actions.cli import results_github_actions


@dataclass(frozen=True)
class _FakeCase:
    classname: str
    name: str
    outcome: str
    time_s: float
    message: str = ""
    properties: tuple[tuple[str, str], ...] = ()


@dataclass(frozen=True)
class _FakeReport:
    suite_name: str
    testcases: tuple[_FakeCase, ...]
    xml: str = "<testsuites/>"

    @property
    def tests(self) -> int:
        return len(self.testcases)

    @property
    def passed(self) -> int:
        return sum(1 for c in self.testcases if c.outcome == "passed")

    @property
    def failures(self) -> int:
        return sum(1 for c in self.testcases if c.outcome == "failure")

    @property
    def errors(self) -> int:
        return sum(1 for c in self.testcases if c.outcome == "error")

    @property
    def skipped(self) -> int:
        return sum(1 for c in self.testcases if c.outcome == "skipped")

    @property
    def time_s(self) -> float:
        return round(sum(c.time_s for c in self.testcases), 3)

    def summary_dict(self, *, output: Path | None = None) -> dict[str, object]:
        data: dict[str, object] = {
            "suite_name": self.suite_name,
            "tests": self.tests,
            "passed": self.passed,
            "failures": self.failures,
            "errors": self.errors,
            "skipped": self.skipped,
            "time_s": self.time_s,
        }
        if output is not None:
            data["output"] = str(output)
        return data


def _patch_wrapper_calls(monkeypatch, *, calls: dict[str, object], report: _FakeReport):
    def collect_run_folders(runs_dir: Path) -> list[Path]:
        calls.setdefault("collect_run_folders", []).append(Path(runs_dir))  # type: ignore[union-attr]
        if not runs_dir.is_dir():
            raise FileNotFoundError(f"Runs directory does not exist: {runs_dir}")
        return sorted(p for p in runs_dir.iterdir() if p.is_dir() or p.is_symlink())

    def load_planned_trials(path: Path) -> list[dict[str, object]]:
        calls["planned_path"] = Path(path)
        return json.loads(Path(path).read_text(encoding="utf-8"))

    def write_junit(
        output: Path,
        run_folders,
        *,
        planned=None,
        suite_name: str = "livingproof-scenarios",
        report_base_url: str | None = None,
    ) -> _FakeReport:
        calls["write_junit"] = {
            "output": Path(output),
            "run_folders": [Path(p) for p in run_folders],
            "planned": planned,
            "suite_name": suite_name,
            "report_base_url": report_base_url,
        }
        Path(output).parent.mkdir(parents=True, exist_ok=True)
        Path(output).write_text(report.xml, encoding="utf-8")
        return report

    monkeypatch.setattr(junit_wrapper, "collect_run_folders", collect_run_folders)
    monkeypatch.setattr(junit_wrapper, "load_planned_trials", load_planned_trials)
    monkeypatch.setattr(junit_wrapper, "write_junit", write_junit)
    return junit_wrapper


def _sample_report() -> _FakeReport:
    return _FakeReport(
        suite_name="suite | `demo`\nline",
        testcases=(
            _FakeCase(
                classname="livingproof.hallway",
                name="hallway [robot=burger]",
                outcome="passed",
                time_s=4.5,
                message="",
                properties=(
                    ("scenario_id", "hallway"),
                    ("report_url", "https://example.com/reports/#run=01"),
                ),
            ),
            _FakeCase(
                classname="livingproof.doorway",
                name="doorway [robot=burger|v1]",
                outcome="failure",
                time_s=8.0,
                message="Fell | `here`\nsecond line",
                properties=(
                    ("scenario_id", "doorway"),
                    ("report_url", "javascript:alert(1)"),
                ),
            ),
            _FakeCase(
                classname="livingproof.ramp",
                name="ramp [robot=burger]",
                outcome="error",
                time_s=0.0,
                message="Missing planned run",
                properties=(
                    ("scenario_id", "ramp"),
                    ("report_url", "https://example.com/a(b)"),
                ),
            ),
            _FakeCase(
                classname="livingproof.stairs",
                name="stairs [robot=burger]",
                outcome="skipped",
                time_s=0.0,
                message="Unsupported surface",
            ),
        ),
    )


def test_export_junit_results_dir_and_cli_outputs(tmp_path, monkeypatch):
    calls: dict[str, object] = {}
    report = _sample_report()
    _patch_wrapper_calls(monkeypatch, calls=calls, report=report)

    results_dir = tmp_path / "results"
    run_a = results_dir / "runs" / "0193a8f0-0000-7000-8000-000000000001"
    run_b = results_dir / "runs" / "0193a8f0-0000-7000-8000-000000000002"
    run_a.mkdir(parents=True)
    run_b.mkdir(parents=True)
    planned = tmp_path / "planned.json"
    planned.write_text('[{"trial": "t1"}]', encoding="utf-8")
    out_xml = tmp_path / "artifacts" / "scenarios.xml"
    summary_md = tmp_path / "summary.md"
    gh_out = tmp_path / "github-output"

    res = CliRunner().invoke(
        results_github_actions,
        [
            "export-junit",
            "--results-dir",
            str(results_dir),
            "--planned",
            str(planned),
            "--out",
            str(out_xml),
            "--suite-name",
            "burger-scenarios",
            "--report-base-url",
            "https://example.com/reports/",
            "--summary-file",
            str(summary_md),
            "--artifact-name",
            "livingproof-scenario-junit-7-1",
            "--check-url",
            "https://github.com/org/repo/runs/42",
            "--github-output",
            str(gh_out),
            "--json",
        ],
    )
    assert res.exit_code == 0, res.output
    assert out_xml.is_file()
    payload = json.loads(res.output)
    assert payload["tests"] == 4
    assert payload["passed"] == 1
    assert payload["failures"] == 1
    assert payload["errors"] == 1
    assert payload["skipped"] == 1
    assert payload["time_s"] == 12.5
    assert payload["output"] == str(out_xml)

    write_call = calls["write_junit"]
    assert write_call["run_folders"] == [run_a, run_b]  # type: ignore[index]
    assert write_call["planned"] == [{"trial": "t1"}]  # type: ignore[index]
    assert write_call["suite_name"] == "burger-scenarios"  # type: ignore[index]
    assert write_call["report_base_url"] == "https://example.com/reports/"  # type: ignore[index]

    gh_lines = dict(line.split("=", 1) for line in gh_out.read_text(encoding="utf-8").splitlines())
    assert gh_lines == {
        "output": str(out_xml),
        "exists": "true",
        "tests": "4",
        "passed": "1",
        "failures": "1",
        "errors": "1",
        "skipped": "1",
        "time_s": "12.500",
    }

    summary = summary_md.read_text(encoding="utf-8")
    assert "### Scenario JUnit report: suite \\| \\`demo\\` line" in summary
    assert "Check: https://github.com/org/repo/runs/42" in summary
    assert "JUnit XML artifact: `livingproof-scenario-junit-7-1`" in summary
    assert "[View](https://example.com/reports/#run=01)" in summary
    assert "javascript:alert(1)" not in summary
    assert "https://example.com/a(b)" not in summary
    assert "Fell \\| \\`here\\` second line" in summary
    assert "| SKIPPED | stairs |" in summary
    assert "Non-blocking CI test report." in summary


def test_export_junit_rejects_symlink_missing_file_and_empty_dir(tmp_path, monkeypatch):
    calls: dict[str, object] = {}
    wrapper = _patch_wrapper_calls(monkeypatch, calls=calls, report=_sample_report())

    missing = tmp_path / "missing"
    with pytest.raises(FileNotFoundError, match="Results directory does not exist"):
        wrapper.export_junit_report(tmp_path / "out.xml", results_dir=missing)

    regular_file = tmp_path / "not-a-dir"
    regular_file.write_text("x", encoding="utf-8")
    with pytest.raises(NotADirectoryError, match="not a directory"):
        wrapper.export_junit_report(tmp_path / "out.xml", results_dir=regular_file)

    real = tmp_path / "real"
    (real / "runs").mkdir(parents=True)
    link = tmp_path / "link"
    link.symlink_to(real)
    with pytest.raises(ValueError, match="must not be a symlink"):
        wrapper.export_junit_report(tmp_path / "out.xml", results_dir=link)

    with pytest.raises(ValueError, match="No run folders were found"):
        wrapper.export_junit_report(tmp_path / "out.xml", results_dir=real)


def test_export_junit_cli_requires_at_least_one_input(tmp_path):
    res = CliRunner().invoke(
        results_github_actions,
        ["export-junit", "--out", str(tmp_path / "out.xml")],
    )
    assert res.exit_code != 0
    assert "Provide at least one of --run, --runs-dir, --results-dir, or --planned" in res.output


def test_export_junit_cli_rejects_newline_in_output_for_github_output(tmp_path, monkeypatch):
    _patch_wrapper_calls(monkeypatch, calls={}, report=_sample_report())
    real = tmp_path / "real"
    (real / "runs" / "r1").mkdir(parents=True)
    bad_out = tmp_path / "bad\nexists=false.xml"
    gh_out = tmp_path / "github-output"
    res = CliRunner().invoke(
        results_github_actions,
        [
            "export-junit",
            "--results-dir",
            str(real),
            "--out",
            str(bad_out),
            "--github-output",
            str(gh_out),
        ],
    )
    assert res.exit_code != 0
    assert "must not contain newline characters" in res.output
    assert not bad_out.exists()
    assert not gh_out.exists()


def test_format_step_summary_escapes_html_links_images_and_code_spans():
    report = _FakeReport(
        suite_name='<a href="https://evil.example">Click</a> & [link](https://evil.example)',
        testcases=(
            _FakeCase(
                classname="livingproof.s",
                name="![x](https://tracker.example/p.png)",
                outcome="failure",
                time_s=0.5,
                message='<img src="https://tracker.example/i.png"> [click](https://evil.example)',
                properties=(("report_url", "https://@example.com/run/1"),),
            ),
        ),
    )
    summary = junit_wrapper.format_step_summary(
        report,  # type: ignore[arg-type]
        artifact_name="a`[click](https://evil.example)`b",
        check_url="https://user:pass@example.com/run/1",
    )
    assert "<a " not in summary
    assert "<img " not in summary
    assert "&lt;a href=" in summary
    assert "&lt;img src=" in summary
    assert "&amp;" in summary
    assert "\\[link\\](https://evil.example)" in summary
    assert "\\[click\\](https://evil.example)" in summary
    assert "``a`[click](https://evil.example)`b``" in summary
    assert "Check:" not in summary
    assert "[View](" not in summary

    empty_artifact_summary = junit_wrapper.format_step_summary(
        report,  # type: ignore[arg-type]
        artifact_name="\x01\t\x02",
    )
    assert "JUnit XML artifact:" not in empty_artifact_summary


def test_format_step_summary_bounds_rows_and_blocks_unsafe_check_url():
    cases = tuple(
        _FakeCase(
            classname="livingproof.s",
            name=f"case-{i}",
            outcome="passed",
            time_s=0.1,
        )
        for i in range(60)
    )
    report = _FakeReport(suite_name="many", testcases=cases)
    summary = junit_wrapper.format_step_summary(
        report,  # type: ignore[arg-type]
        check_url="https://@example.com/run/1",
    )
    assert "Check:" not in summary
    assert "... and 10 more testcase(s) in the JUnit XML artifact." in summary
    assert "case-49" in summary
    assert "case-50" not in summary


def test_export_junit_end_to_end_with_livingproof_results(tmp_path):
    from livingproof_results import RunWriter, save_run

    store = tmp_path / "results"
    for name, verdict, reason in (
        ("pass", "PASS", "Reached goal."),
        ("fail", "FAIL", "Fell in doorway."),
    ):
        src = tmp_path / f"{name}-src"
        evidence = tmp_path / f"{name}.txt"
        evidence.write_text(f"evidence {name}\n", encoding="utf-8")
        writer = RunWriter(src)
        writer.add_file(
            evidence,
            "file",
            title=f"{name} evidence",
            description="End-to-end JUnit export test evidence.",
            dest="media/note.txt",
        )
        writer.add_evaluator(
            "fixture-eval",
            title="Fixture evaluator",
            version="1.0.0",
            verdict=verdict,
            reasons=[reason],
        )
        writer.finish(
            trial=f"trial-{name}",
            verdict=verdict,
            started_at="2027-01-01T00:00:00+00:00",
            provenance={
                "robot": {"name": "burger"},
                "simulator": {"name": "mock"},
                "completed_at": "2027-01-01T00:00:05+00:00",
            },
        )
        save_run(store, src)

    planned = tmp_path / "planned.json"
    planned.write_text(
        json.dumps(
            [
                {
                    "trial": "trial-pass",
                    "scenario": "hallway",
                    "robot": "burger",
                    "simulator": "mock",
                },
                {
                    "trial": "trial-fail",
                    "scenario": "doorway",
                    "robot": "burger",
                    "simulator": "mock",
                },
                {
                    "trial": "trial-missing",
                    "scenario": "ramp",
                    "robot": "burger",
                    "simulator": "mock",
                },
            ]
        ),
        encoding="utf-8",
    )
    out_xml = tmp_path / "scenarios.xml"
    summary_md = tmp_path / "summary.md"
    res = CliRunner().invoke(
        results_github_actions,
        [
            "export-junit",
            "--results-dir",
            str(store),
            "--planned",
            str(planned),
            "--out",
            str(out_xml),
            "--report-base-url",
            "https://example.com/reports/",
            "--summary-file",
            str(summary_md),
            "--json",
        ],
    )
    assert res.exit_code == 0, res.output
    payload = json.loads(res.output)
    assert payload["tests"] == 3
    assert payload["passed"] == 1
    assert payload["failures"] == 1
    assert payload["errors"] == 1
    assert payload["skipped"] == 0
    assert out_xml.is_file()
    summary = summary_md.read_text(encoding="utf-8")
    assert "| PASS | hallway |" in summary
    assert "| FAIL | doorway |" in summary
    assert "| ERROR | ramp |" in summary
    assert "[View](https://example.com/reports/" in summary
