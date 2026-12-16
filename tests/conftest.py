# SPDX-License-Identifier: Apache-2.0
import json
import zipfile
from io import BytesIO
from pathlib import Path

import pytest
from livingproof_results import RunWriter

ROOT = Path(__file__).resolve().parents[1]
FIXTURE_STORE = ROOT / "fixtures" / "local"
FIXTURE_RUN_ID = "0193a8f0-0000-7000-8000-000000000001"


def make_run(folder: Path, payload: bytes = b"evidence", *, run_id: str | None = None) -> str:
    """Write a valid run folder (run.json plus one evidence file) and return its id."""
    folder.parent.mkdir(parents=True, exist_ok=True)
    source = folder.parent / f"{folder.name}-evidence.bin"
    source.write_bytes(payload)
    writer = RunWriter(folder, run_id=run_id)
    writer.add_file(
        source,
        "file",
        title="Evidence",
        description="Evidence bytes for the store adapter tests.",
        dest="media/evidence.bin",
    )
    writer.add_evaluator("demo", title="Demo", version="1.0.0", verdict="PASS")
    writer.finish(trial="demo-trial", verdict="PASS", started_at="2026-12-07T06:00:00Z")
    return writer.id


def zip_tree(root: Path) -> bytes:
    """Zip every file under ``root`` the way actions/upload-artifact does."""
    buf = BytesIO()
    with zipfile.ZipFile(buf, "w") as archive:
        for path in sorted(root.rglob("*")):
            if path.is_file():
                archive.write(path, path.relative_to(root).as_posix())
    return buf.getvalue()


def snapshot(root: Path) -> dict[str, bytes | None]:
    """Map every path under ``root`` (directories as None) to its bytes."""
    if not root.exists():
        return {}
    return {
        path.relative_to(root).as_posix(): path.read_bytes() if path.is_file() else None
        for path in sorted(root.rglob("*"))
    }


def assert_same_results(actual: Path, expected: Path) -> None:
    """Assert two results folders hold the same runs and list the same index runs.

    ``index.json`` is compared by its ``runs`` only: its descriptor (``producer``,
    ``generated_at``, ``source``, ``limit``) describes each write, not the runs.
    """
    actual_files = snapshot(actual)
    expected_files = snapshot(expected)
    actual_index = json.loads(actual_files.pop("index.json"))
    expected_index = json.loads(expected_files.pop("index.json"))
    assert actual_files == expected_files
    assert actual_index["runs"] == expected_index["runs"]


@pytest.fixture
def fixture_archive(tmp_path) -> bytes:
    from livingproof_results_github_actions import adapter

    adapter.stage_results(FIXTURE_STORE, tmp_path / "fixture-stage")
    return zip_tree(tmp_path / "fixture-stage")
