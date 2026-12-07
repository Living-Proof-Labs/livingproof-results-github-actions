# SPDX-License-Identifier: Apache-2.0
"""Retrieve a GitHub Actions artifact and materialize a canonical Results folder."""

import json
import re
import zipfile
from io import BytesIO
from pathlib import Path, PurePosixPath
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

REF_PATTERN = re.compile(
    r"(?P<owner>[A-Za-z0-9_.-]+)/(?P<repo>[A-Za-z0-9_.-]+)"
    r"(?:#|/artifacts/)(?P<artifact_id>[1-9][0-9]*)"
)
RUN_ID_PATTERN = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}")


def parse_run_ref(run_ref: str) -> tuple[str, str, str]:
    """Parse ``owner/repo#artifact_id`` or ``owner/repo/artifacts/artifact_id``."""
    match = REF_PATTERN.fullmatch(run_ref.strip())
    if not match:
        raise ValueError(
            f"Invalid RUN_REF {run_ref!r}. Expected 'owner/repo#artifact_id' "
            "or 'owner/repo/artifacts/artifact_id'."
        )
    return match.group("owner"), match.group("repo"), match.group("artifact_id")


def download_artifact_zip(owner: str, repo: str, artifact_id: str, token: str) -> bytes:
    """Download an artifact zip from GitHub Actions using caller-supplied credentials."""
    if not token or not token.strip():
        raise ValueError("Missing GitHub credentials (set GH_TOKEN or GITHUB_TOKEN).")
    url = f"https://api.github.com/repos/{owner}/{repo}/actions/artifacts/{artifact_id}/zip"
    request = Request(
        url,
        headers={
            "Accept": "application/vnd.github+json",
            "Authorization": f"Bearer {token.strip()}",
            "X-GitHub-Api-Version": "2022-11-28",
        },
    )
    try:
        with urlopen(request, timeout=60) as response:
            return response.read()
    except HTTPError as exc:
        raise RuntimeError(
            f"GitHub Actions artifact request failed with HTTP {exc.code} for {owner}/{repo}#{artifact_id}."
        ) from None
    except URLError as exc:
        raise RuntimeError(
            f"GitHub Actions artifact request failed for {owner}/{repo}#{artifact_id}: {exc.reason}."
        ) from None


def materialize_results_zip(archive_bytes: bytes, output_dir: Path) -> list[str]:
    """Extract ``runs/<id>.json`` files from an artifact archive and rebuild ``index.json``."""
    output_dir.mkdir(parents=True, exist_ok=True)
    runs_dir = output_dir / "runs"
    runs_dir.mkdir(parents=True, exist_ok=True)

    loaded_ids: list[str] = []
    with zipfile.ZipFile(BytesIO(archive_bytes)) as archive:
        for info in archive.infolist():
            if info.is_dir():
                continue
            member = PurePosixPath(info.filename)
            if member.is_absolute() or ".." in member.parts:
                raise ValueError(f"Unsafe archive entry path: {info.filename!r}")
            if len(member.parts) != 2 or member.parts[0] != "runs" or member.suffix != ".json":
                continue
            run_id = member.stem
            if not RUN_ID_PATTERN.fullmatch(run_id) or ".." in run_id:
                raise ValueError(f"Invalid run ID in archive: {run_id!r}")
            payload = json.loads(archive.read(info).decode("utf-8"))
            (runs_dir / f"{run_id}.json").write_text(
                json.dumps(payload, indent=2) + "\n", encoding="utf-8"
            )
            loaded_ids.append(run_id)

    if not loaded_ids:
        raise ValueError("Artifact archive contained no runs/<id>.json entries.")

    entries: list[dict] = []
    for run_path in sorted(runs_dir.glob("*.json")):
        payload = json.loads(run_path.read_text(encoding="utf-8"))
        entry = {"id": payload.get("id", run_path.stem)}
        for key in ("timestamp", "scenario", "outcome", "robot"):
            if key in payload:
                entry[key] = payload[key]
        entries.append(entry)
    (output_dir / "index.json").write_text(
        json.dumps({"runs": entries}, indent=2) + "\n", encoding="utf-8"
    )
    return sorted(loaded_ids)


def load_artifact(
    run_ref: str,
    output_dir: Path,
    token: str,
    fetcher=None,
) -> list[str]:
    """Download one GitHub Actions artifact and materialize the standard Results folder."""
    owner, repo, artifact_id = parse_run_ref(run_ref)
    archive_bytes = (fetcher or download_artifact_zip)(owner, repo, artifact_id, token)
    return materialize_results_zip(archive_bytes, output_dir)
