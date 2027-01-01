# SPDX-License-Identifier: Apache-2.0
import os
import subprocess
import sys
from importlib.metadata import entry_points
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def test_livingproof_discovers_the_command_under_livingproof_commands():
    """The installed distribution registers its Click group where livingproof looks for plugins."""
    from click.testing import CliRunner

    from livingproof_results_github_actions.cli import results_github_actions

    eps = [
        ep
        for ep in entry_points(group="livingproof.commands")
        if ep.dist is not None and ep.dist.name == "livingproof-results-github-actions"
    ]
    assert [ep.name for ep in eps] == ["results-github-actions"]
    command = eps[0].load()
    assert command is results_github_actions
    res = CliRunner().invoke(command, ["--help"])
    assert res.exit_code == 0, res.output
    for name in ("list", "stage", "load", "prepare-history", "export-junit"):
        assert name in res.output


def test_clean_wheel_install_and_help(tmp_path):
    dist_dir = tmp_path / "dist"
    subprocess.run(
        [sys.executable, "-m", "build", "--wheel", "--no-isolation", "--outdir", str(dist_dir)],
        cwd=ROOT,
        check=True,
    )
    (wheel,) = dist_dir.glob("livingproof_results_github_actions-*.whl")

    from zipfile import ZipFile

    with ZipFile(wheel) as archive:
        names = archive.namelist()
        license_entries = [name for name in names if name.endswith(".dist-info/licenses/LICENSE")]
        assert len(license_entries) == 1, f"expected dist-info/licenses/LICENSE in {names}"
        wheel_license = archive.read(license_entries[0]).decode("utf-8")
        assert "Apache License" in wheel_license
        assert "Version 2.0" in wheel_license
        assert wheel_license == (ROOT / "LICENSE").read_text(encoding="utf-8")

        (metadata_entry,) = [name for name in names if name.endswith(".dist-info/METADATA")]
        metadata_text = archive.read(metadata_entry).decode("utf-8")
        assert "License-Expression: Apache-2.0" in metadata_text.splitlines()

    venv_dir = tmp_path / "venv"
    subprocess.run(["uv", "venv", "--python", sys.executable, str(venv_dir)], check=True)
    bin_dir = venv_dir / ("Scripts" if os.name == "nt" else "bin")
    python = bin_dir / "python"
    cli_bin = bin_dir / "livingproof-results-github-actions"

    subprocess.run(
        ["uv", "pip", "install", "--python", str(python), "--no-cache", str(wheel)],
        check=True,
    )

    help_res = subprocess.run([str(cli_bin), "--help"], capture_output=True, text=True, check=True)
    assert "load" in help_res.stdout

    load_help = subprocess.run(
        [str(cli_bin), "load", "--help"], capture_output=True, text=True, check=True
    )
    assert "--output" in load_help.stdout

    discovered = subprocess.run(
        [
            str(python),
            "-c",
            (
                "from importlib.metadata import entry_points; "
                "(ep,) = [e for e in entry_points(group='livingproof.commands') "
                "if e.dist.name == 'livingproof-results-github-actions']; "
                "print(ep.name); ep.load().main(['--help'], standalone_mode=False)"
            ),
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    assert discovered.stdout.splitlines()[0] == "results-github-actions"
    assert "load" in discovered.stdout


def test_stage_and_load_work_with_the_lowest_allowed_livingproof_results(tmp_path):
    """Install the built wheel's own requirements at their ``>=`` floors and use the CLI."""
    import json
    import re
    import tomllib
    from importlib.metadata import PathDistribution
    from zipfile import ZipFile

    from packaging.version import Version

    dist_dir = tmp_path / "dist"
    subprocess.run(
        [sys.executable, "-m", "build", "--wheel", "--no-isolation", "--outdir", str(dist_dir)],
        cwd=ROOT,
        check=True,
    )
    (wheel,) = dist_dir.glob("livingproof_results_github_actions-*.whl")
    with ZipFile(wheel) as archive:
        archive.extractall(tmp_path / "unpacked")
    (dist_info,) = (tmp_path / "unpacked").glob("*.dist-info")
    requirements = list(PathDistribution(dist_info).requires or [])
    floors = {}
    for requirement in requirements:
        match = re.fullmatch(r"([A-Za-z0-9_.-]+)>=([0-9][0-9.]*)", requirement)
        assert match, f"expected a plain '>=' floor, got {requirement!r}"
        floors[match.group(1)] = match.group(2)
    assert "livingproof-results" in floors
    # 4.0.0 is the first release that accepts self-describing run folders (artifact
    # title, description, size_bytes and producer; evaluator title), which the fixture
    # and every current verifier run use. 3.x and earlier refuse them, so stage below
    # fails at a lower floor. 2.5.3 added both robot forms, which 4.0.0 keeps.
    self_describing = Version("4.0.0")
    declared_floor = Version(floors["livingproof-results"])
    assert declared_floor >= self_describing

    lock = tomllib.loads((ROOT / "uv.lock").read_text(encoding="utf-8"))
    project_entry = next(
        package
        for package in lock["package"]
        if package["name"] == "livingproof-results-github-actions"
    )
    locked_spec = next(
        item["specifier"]
        for item in project_entry["metadata"]["requires-dist"]
        if item["name"] == "livingproof-results"
    )
    locked_floor_match = re.fullmatch(r">=([0-9][0-9.]*)", locked_spec)
    assert locked_floor_match, f"expected a plain '>=' floor, got {locked_spec!r}"
    locked_floor = Version(locked_floor_match.group(1))
    assert locked_floor >= self_describing
    resolved = next(
        package["version"]
        for package in lock["package"]
        if package["name"] == "livingproof-results"
    )
    assert Version(resolved) >= locked_floor

    venv_dir = tmp_path / "venv"
    subprocess.run(["uv", "venv", "--python", sys.executable, str(venv_dir)], check=True)
    bin_dir = venv_dir / ("Scripts" if os.name == "nt" else "bin")
    python = bin_dir / "python"
    subprocess.run(
        [
            "uv",
            "pip",
            "install",
            "--python",
            str(python),
            "--no-cache",
            "--resolution",
            "lowest-direct",
            *requirements,
            str(wheel),
        ],
        check=True,
    )
    # The locked release accepts an object robot and the legacy string form.
    schema_probe = subprocess.run(
        [
            sys.executable,
            "-c",
            (
                "import json, jsonschema; "
                "from livingproof_results import schema_text; "
                "schema = json.loads(schema_text()); "
                "robot = schema['properties']['provenance']['properties']['robot']; "
                "obj = next(b for b in robot['oneOf'] if b.get('type') == 'object'); "
                "assert 'name' in obj['required']; "
                "name = obj['properties']['name']; "
                "assert name['type'] == 'string' and name.get('pattern'); "
                "jsonschema.validate({'name': 'fixture-bot'}, robot); "
                "jsonschema.validate('fixture-bot', robot)"
            ),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert schema_probe.returncode == 0, schema_probe.stderr

    cli = [str(bin_dir / "livingproof-results-github-actions")]
    stage_dir = tmp_path / "stage"
    subprocess.run(
        [*cli, "stage", "--source", str(ROOT / "fixtures" / "local"), "--output", str(stage_dir)],
        check=True,
        capture_output=True,
        text=True,
    )
    loaded_dir = tmp_path / "loaded"
    load_script = (
        "import io, sys, zipfile; from pathlib import Path; "
        "from livingproof_results_github_actions.adapter import load_artifact; "
        "stage = Path(sys.argv[1]); buf = io.BytesIO(); "
        "z = zipfile.ZipFile(buf, 'w'); "
        "[z.write(p, p.relative_to(stage).as_posix()) for p in sorted(stage.rglob('*')) "
        "if p.is_file()]; z.close(); "
        "print(load_artifact('o/r#1', Path(sys.argv[2]), 't', "
        "fetcher=lambda *_: buf.getvalue())['runs'])"
    )
    loaded = subprocess.run(
        [str(python), "-c", load_script, str(stage_dir), str(loaded_dir)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert loaded.returncode == 0, loaded.stderr
    run_dir = loaded_dir / "runs" / "0193a8f0-0000-7000-8000-000000000001"
    verified = subprocess.run(  # noqa: PLW1510
        [str(bin_dir / "livingproof-results"), "verify", str(run_dir)],
        capture_output=True,
        text=True,
    )
    assert verified.returncode == 0, verified.stderr
    document = json.loads((run_dir / "run.json").read_text(encoding="utf-8"))
    robot_name = document["provenance"]["robot"]["name"]
    assert isinstance(robot_name, str) and robot_name
