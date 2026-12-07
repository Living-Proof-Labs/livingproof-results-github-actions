# SPDX-License-Identifier: Apache-2.0
"""Retrieve and stage GitHub Actions artifacts in the canonical Results folder layout."""

import json
import re
import stat
import tempfile
import warnings
import zipfile
from collections.abc import Callable
from io import BytesIO
from pathlib import Path, PurePosixPath
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import urlparse
from urllib.request import HTTPRedirectHandler, Request, build_opener

from livingproof_results import (
    DEFAULT_PAGE_LIMIT,
    MAX_PAGE_LIMIT,
    CorruptRunWarning,
    Page,
    StoreUnavailableError,
    list_runs,
    load_run,
    open_stored_run,
    rebuild_index,
    save_run,
    verify_run,
)

REPO_PATTERN = re.compile(r"(?P<owner>[A-Za-z0-9_.-]+)/(?P<repo>[A-Za-z0-9_.-]+)")
REF_PATTERN = re.compile(
    r"(?P<owner>[A-Za-z0-9_.-]+)/(?P<repo>[A-Za-z0-9_.-]+)"
    r"(?:#|/artifacts/)(?P<artifact_id>[1-9][0-9]*)"
)

_TRANSIENT_HTTP_CODES = {429, 500, 502, 503, 504}


class _StripAuthOnCrossOriginRedirect(HTTPRedirectHandler):
    """Do not forward GitHub Bearer tokens to redirected artifact storage hosts."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        redirected = super().redirect_request(req, fp, code, msg, headers, newurl)
        if (
            redirected is not None
            and urlparse(req.full_url).netloc != urlparse(redirected.full_url).netloc
        ):
            redirected.remove_header("Authorization")
        return redirected


def _open_request(request: Request, *, timeout: int = 60):
    return build_opener(_StripAuthOnCrossOriginRedirect).open(request, timeout=timeout)


def _validate_pagination(limit: int, offset: int) -> tuple[int, int]:
    if isinstance(limit, bool) or not isinstance(limit, int):
        raise TypeError(f"limit must be an integer, got {limit!r}.")
    if limit < 1 or limit > MAX_PAGE_LIMIT:
        raise ValueError(f"limit must be between 1 and {MAX_PAGE_LIMIT}, got {limit}.")
    if isinstance(offset, bool) or not isinstance(offset, int):
        raise TypeError(f"offset must be an integer, got {offset!r}.")
    if offset < 0:
        raise ValueError(f"offset must be >= 0, got {offset}.")
    return limit, offset


def parse_owner_repo(repo_ref: str) -> tuple[str, str]:
    """Parse ``owner/repo``."""
    match = REPO_PATTERN.fullmatch(repo_ref.strip())
    if not match:
        raise ValueError(f"Invalid repository {repo_ref!r}. Expected 'owner/repo'.")
    return match.group("owner"), match.group("repo")


def parse_run_ref(run_ref: str) -> tuple[str, str, str]:
    """Parse ``owner/repo#artifact_id`` or ``owner/repo/artifacts/artifact_id``."""
    match = REF_PATTERN.fullmatch(run_ref.strip())
    if not match:
        raise ValueError(
            f"Invalid RUN_REF {run_ref!r}. Expected 'owner/repo#artifact_id' "
            "or 'owner/repo/artifacts/artifact_id'."
        )
    return match.group("owner"), match.group("repo"), match.group("artifact_id")


def _require_token(token: str) -> str:
    stripped = token.strip() if token else ""
    if not stripped:
        raise ValueError("Missing GitHub credentials (set GH_TOKEN or GITHUB_TOKEN).")
    return stripped


def _github_get(url: str, token: str, *, accept: str) -> bytes:
    auth_token = _require_token(token)
    request = Request(
        url,
        headers={
            "Accept": accept,
            "Authorization": f"Bearer {auth_token}",
            "X-GitHub-Api-Version": "2022-11-28",
        },
    )
    try:
        with _open_request(request, timeout=60) as response:
            return response.read()
    except HTTPError as exc:
        if exc.code == 404:
            raise FileNotFoundError(f"GitHub Actions resource not found ({url}).") from None
        if exc.code in _TRANSIENT_HTTP_CODES:
            raise StoreUnavailableError(
                f"GitHub Actions API temporarily unavailable (HTTP {exc.code}); retry later."
            ) from None
        raise RuntimeError(f"GitHub Actions API request failed with HTTP {exc.code}.") from None
    except (URLError, TimeoutError) as exc:
        reason = getattr(exc, "reason", str(exc))
        raise StoreUnavailableError(
            f"GitHub Actions API unavailable ({reason}); retry later."
        ) from None


def _github_get_json(url: str, token: str) -> dict[str, Any]:
    raw = _github_get(url, token, accept="application/vnd.github+json")
    return json.loads(raw.decode("utf-8"))


def resolve_workflow_id(
    owner: str,
    repo: str,
    workflow: str,
    token: str,
    *,
    json_fetcher: Callable[[str, str], dict[str, Any]] | None = None,
) -> int:
    """Resolve a workflow ID from a workflow filename (e.g. ``verify.yml``), name, or numeric ID."""
    target = workflow.strip()
    if not target:
        raise ValueError("Workflow name or filename cannot be empty.")
    fetch = json_fetcher or _github_get_json
    url = f"https://api.github.com/repos/{owner}/{repo}/actions/workflows?per_page={MAX_PAGE_LIMIT}"
    payload = fetch(url, token)
    for wf in payload.get("workflows", []):
        wf_id = wf.get("id")
        wf_name = str(wf.get("name", ""))
        wf_path = str(wf.get("path", ""))
        wf_file = PurePosixPath(wf_path).name if wf_path else ""
        if target in (str(wf_id), wf_name, wf_path, wf_file):
            return int(wf_id)
    raise FileNotFoundError(f"Workflow {target!r} was not found in {owner}/{repo}.")


def list_workflow_artifacts_page(
    owner: str,
    repo: str,
    workflow: str,
    token: str,
    *,
    name_prefix: str | None = None,
    include_expired: bool = False,
    limit: int = DEFAULT_PAGE_LIMIT,
    offset: int = 0,
    json_fetcher: Callable[[str, str], dict[str, Any]] | None = None,
) -> Page[dict[str, Any]]:
    """List artifacts attached to historical runs of ``workflow`` in ``owner/repo``."""
    valid_limit, valid_offset = _validate_pagination(limit, offset)
    fetch = json_fetcher or _github_get_json
    workflow_id = resolve_workflow_id(owner, repo, workflow, token, json_fetcher=fetch)
    runs_url = (
        f"https://api.github.com/repos/{owner}/{repo}/actions/workflows/"
        f"{workflow_id}/runs?per_page={MAX_PAGE_LIMIT}"
    )
    runs_payload = fetch(runs_url, token)

    filtered: list[dict[str, Any]] = []
    for run in runs_payload.get("workflow_runs", []):
        run_id = run.get("id")
        artifacts_url = (
            f"https://api.github.com/repos/{owner}/{repo}/actions/runs/"
            f"{run_id}/artifacts?per_page={MAX_PAGE_LIMIT}"
        )
        artifacts_payload = fetch(artifacts_url, token)
        for item in artifacts_payload.get("artifacts", []):
            if not include_expired and item.get("expired", False):
                continue
            name = str(item.get("name", ""))
            if name_prefix and not name.startswith(name_prefix):
                continue
            artifact_id = item.get("id")
            filtered.append(
                {
                    "id": artifact_id,
                    "name": name,
                    "run_ref": f"{owner}/{repo}#{artifact_id}",
                    "workflow_run_id": run_id,
                    "run_number": run.get("run_number"),
                    "head_branch": run.get("head_branch"),
                    "head_sha": run.get("head_sha"),
                    "size_in_bytes": item.get("size_in_bytes"),
                    "created_at": item.get("created_at"),
                    "expires_at": item.get("expires_at"),
                    "expired": bool(item.get("expired", False)),
                }
            )

    items = filtered[valid_offset : valid_offset + valid_limit]
    return Page(
        items=items,
        total=len(filtered),
        limit=valid_limit,
        offset=valid_offset,
    )


def list_artifacts_page(
    owner: str,
    repo: str,
    token: str,
    *,
    name_prefix: str | None = None,
    include_expired: bool = False,
    limit: int = DEFAULT_PAGE_LIMIT,
    offset: int = 0,
    fetcher: Callable[[str, str, str], dict[str, Any]] | None = None,
) -> Page[dict[str, Any]]:
    """List GitHub Actions artifacts for ``owner/repo`` with pagination."""
    valid_limit, valid_offset = _validate_pagination(limit, offset)
    if fetcher is not None:
        payload = fetcher(owner, repo, token)
    else:
        url = f"https://api.github.com/repos/{owner}/{repo}/actions/artifacts?per_page={MAX_PAGE_LIMIT}"
        payload = _github_get_json(url, token)

    artifacts = payload.get("artifacts", [])
    filtered: list[dict[str, Any]] = []
    for item in artifacts:
        if not include_expired and item.get("expired", False):
            continue
        name = str(item.get("name", ""))
        if name_prefix and not name.startswith(name_prefix):
            continue
        artifact_id = item.get("id")
        filtered.append(
            {
                "id": artifact_id,
                "name": name,
                "run_ref": f"{owner}/{repo}#{artifact_id}",
                "size_in_bytes": item.get("size_in_bytes"),
                "created_at": item.get("created_at"),
                "expires_at": item.get("expires_at"),
                "expired": bool(item.get("expired", False)),
            }
        )

    items = filtered[valid_offset : valid_offset + valid_limit]
    return Page(
        items=items,
        total=len(filtered),
        limit=valid_limit,
        offset=valid_offset,
    )


def download_artifact_zip(owner: str, repo: str, artifact_id: str, token: str) -> bytes:
    """Download an artifact zip from GitHub Actions using caller-supplied credentials."""
    url = f"https://api.github.com/repos/{owner}/{repo}/actions/artifacts/{artifact_id}/zip"
    return _github_get(url, token, accept="application/vnd.github+json")


def _stored_run_ids(source_dir: Path) -> list[str]:
    """Rebuild the store's ``index.json`` from ``runs/``, then return every run id it lists.

    The index is derived, so a stale one is rebuilt rather than trusted. A run whose
    ``run.json`` cannot be read is an error here, not a silently skipped run.
    """
    with warnings.catch_warnings():
        warnings.simplefilter("error", CorruptRunWarning)
        rebuild_index(source_dir)
    ids: list[str] = []
    offset = 0
    while True:
        entries = list_runs(source_dir, limit=MAX_PAGE_LIMIT, offset=offset)
        ids.extend(entry["id"] for entry in entries)
        if len(entries) < MAX_PAGE_LIMIT:
            return ids
        offset += MAX_PAGE_LIMIT


def _save_all_or_none(store_dir: Path, folders: list[Path]) -> list[Path]:
    """Check the whole batch before saving any run, then ``save_run`` each folder.

    Every folder must verify, hold the run its folder name says, appear once, and not
    collide with a different run already stored under the same id. Only then is anything
    saved, so a refused batch leaves ``store_dir`` unchanged.
    """
    seen: set[str] = set()
    for folder in folders:
        run = verify_run(folder)
        if run.id != folder.name:
            raise ValueError(f"Run folder {folder.name!r} holds run {run.id!r} in run.json.")
        if run.id in seen:
            raise ValueError(f"Run {run.id!r} appears more than once in this batch.")
        seen.add(run.id)
        try:
            stored = open_stored_run(store_dir, run.id)
        except FileNotFoundError:
            continue
        if (stored.folder / "run.json").read_bytes() != (folder / "run.json").read_bytes():
            raise FileExistsError(
                f"A different run {run.id!r} is already stored at {stored.folder}."
            )
    return [save_run(store_dir, folder) for folder in folders]


def stage_results(
    source_dir: Path,
    stage_dir: Path,
    *,
    run_id: str | None = None,
) -> Path:
    """Stage whole run folders from ``source_dir`` into ``stage_dir`` for artifact upload.

    Every run is loaded with ``load_run`` (which verifies it) and the whole batch is checked
    before anything is saved, so a refused stage leaves ``stage_dir`` untouched.
    """
    if not source_dir.is_dir():
        raise FileNotFoundError(f"Source results directory does not exist: {source_dir}")

    run_ids = [run_id] if run_id is not None else _stored_run_ids(source_dir)
    if not run_ids:
        raise FileNotFoundError(f"No runs found in {source_dir / 'runs'}.")

    with tempfile.TemporaryDirectory() as tmp_dir:
        folders = [
            load_run(source_dir, rid, Path(tmp_dir) / str(n) / rid) for n, rid in enumerate(run_ids)
        ]
        _save_all_or_none(stage_dir, folders)
    return stage_dir


def _safe_archive_parts(name: str, info: zipfile.ZipInfo) -> tuple[str, ...]:
    parts = tuple(name.split("/"))
    if (
        "\\" in name
        or any(part in ("", ".", "..") for part in parts)
        or stat.S_ISLNK(info.external_attr >> 16)
    ):
        raise ValueError(f"Unsafe archive entry path: {name!r}")
    return parts


def _extract_run_folders(archive_bytes: bytes, root: Path) -> list[Path]:
    """Extract each ``runs/<id>/...`` entry of the archive under ``root``; return the folders."""
    with zipfile.ZipFile(BytesIO(archive_bytes)) as archive:
        for info in archive.infolist():
            parts = _safe_archive_parts(info.filename.rstrip("/"), info)
            if info.is_dir() or len(parts) < 3 or parts[0] != "runs":
                continue
            target = root.joinpath(*parts)
            if target.exists():
                raise ValueError(f"Duplicate archive entry: {info.filename!r}")
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(archive.read(info))
    runs_root = root / "runs"
    return (
        sorted(path for path in runs_root.iterdir() if path.is_dir()) if runs_root.is_dir() else []
    )


def materialize_results_zip(archive_bytes: bytes, output_dir: Path) -> list[Path]:
    """Save every ``runs/<id>/`` folder in the archive into ``output_dir`` with ``save_run``.

    The whole batch is checked first (``run.json`` schema, safe paths, every SHA-256, no
    unlisted files, folder name, duplicates and id collisions with ``output_dir``), so a bad
    archive leaves ``output_dir`` unchanged.
    Returns the stored run folders, sorted by id.
    """
    with tempfile.TemporaryDirectory() as tmp_dir:
        folders = _extract_run_folders(archive_bytes, Path(tmp_dir))
        if not folders:
            raise ValueError("Artifact archive contained no runs/<id>/run.json entries.")
        return _save_all_or_none(output_dir, folders)


def load_artifact(
    run_ref: str,
    output_dir: Path,
    token: str,
    fetcher: Callable[[str, str, str, str], bytes] | None = None,
) -> dict[str, Any]:
    """Download one GitHub Actions artifact and materialize the standard Results folder."""
    owner, repo, artifact_id = parse_run_ref(run_ref)
    archive_bytes = (fetcher or download_artifact_zip)(owner, repo, artifact_id, token)
    stored = materialize_results_zip(archive_bytes, output_dir)
    return {
        "index": str(rebuild_index(output_dir)),
        "runs": [folder.name for folder in stored],
        "manifests": {folder.name: str(folder / "run.json") for folder in stored},
    }


def load_workflow_artifact(
    owner: str,
    repo: str,
    workflow: str,
    output_dir: Path,
    token: str,
    *,
    name_prefix: str | None = None,
    json_fetcher: Callable[[str, str], dict[str, Any]] | None = None,
    zip_fetcher: Callable[[str, str, str, str], bytes] | None = None,
) -> dict[str, Any]:
    """Load the latest matching artifact from historical runs of ``workflow``."""
    page = list_workflow_artifacts_page(
        owner,
        repo,
        workflow,
        token,
        name_prefix=name_prefix,
        limit=1,
        offset=0,
        json_fetcher=json_fetcher,
    )
    if not page.items:
        raise FileNotFoundError(
            f"No active artifacts found for workflow {workflow!r} in {owner}/{repo}."
        )
    return load_artifact(page.items[0]["run_ref"], output_dir, token, fetcher=zip_fetcher)
