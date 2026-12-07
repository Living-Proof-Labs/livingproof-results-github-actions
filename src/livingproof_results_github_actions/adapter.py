# SPDX-License-Identifier: Apache-2.0
"""Retrieve and stage GitHub Actions artifacts in the canonical Results folder layout."""

import json
import re
import tempfile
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
    Page,
    StoreUnavailableError,
    store,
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
    valid_limit, valid_offset = store.validate_pagination(limit, offset)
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
    valid_limit, valid_offset = store.validate_pagination(limit, offset)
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


def stage_results(
    source_dir: Path,
    stage_dir: Path,
    *,
    run_id: str | None = None,
) -> Path:
    """Stage canonical results from ``source_dir`` into ``stage_dir`` for artifact upload."""
    if not source_dir.is_dir():
        raise FileNotFoundError(f"Source results directory does not exist: {source_dir}")

    if run_id is not None:
        run_ids = [store.validate_run_id(run_id)]
        store.run_dir(source_dir, run_ids[0], must_exist=True)
    else:
        run_ids = store._all_run_ids(source_dir)
        if not run_ids:
            raise FileNotFoundError(f"No runs found in {source_dir / 'runs'}.")

    store.init_store(stage_dir)
    for rid in run_ids:
        payload = store.load_run(source_dir, rid)
        store.save_run(stage_dir, rid, payload)
        for rel_file in store._all_run_files(source_dir, rid):
            src_file = store.file_path(source_dir, rid, rel_file, must_exist=True)
            store.save_file(stage_dir, rid, src_file, rel_file)
    return stage_dir


def materialize_results_zip(archive_bytes: bytes, output_dir: Path) -> list[str]:
    """Extract ``runs/<id>/run.json`` and payload files, then rebuild indexes."""
    store.init_store(output_dir)

    runs_payloads: dict[str, dict[str, Any]] = {}
    run_files: list[tuple[str, str, bytes]] = []

    with zipfile.ZipFile(BytesIO(archive_bytes)) as archive:
        for info in archive.infolist():
            if info.is_dir():
                continue
            member = PurePosixPath(info.filename)
            if member.is_absolute() or ".." in member.parts:
                raise ValueError(f"Unsafe archive entry path: {info.filename!r}")
            if len(member.parts) < 3 or member.parts[0] != "runs":
                continue
            run_id = store.validate_run_id(member.parts[1])
            rel_inside_run = PurePosixPath(*member.parts[2:]).as_posix()
            if rel_inside_run == "run.json":
                payload = json.loads(archive.read(info).decode("utf-8"))
                if not isinstance(payload, dict):
                    raise TypeError(f"Expected a JSON object in {info.filename!r}.")
                runs_payloads[run_id] = payload
            elif rel_inside_run == "index.json":
                continue
            else:
                run_files.append((run_id, rel_inside_run, archive.read(info)))

    if not runs_payloads:
        raise ValueError("Artifact archive contained no runs/<id>/run.json entries.")

    for run_id, payload in sorted(runs_payloads.items()):
        store.save_run(output_dir, run_id, payload)

    if run_files:
        with tempfile.TemporaryDirectory() as tmp_dir:
            tmp_root = Path(tmp_dir)
            for idx, (run_id, rel_path, content) in enumerate(run_files):
                if run_id not in runs_payloads:
                    raise ValueError(
                        f"Archive contains file {rel_path!r} for run {run_id!r} without run.json."
                    )
                staged_tmp = tmp_root / f"blob-{idx}"
                staged_tmp.write_bytes(content)
                store.save_file(output_dir, run_id, staged_tmp, rel_path)

    return sorted(runs_payloads)


def load_artifact(
    run_ref: str,
    output_dir: Path,
    token: str,
    fetcher: Callable[[str, str, str, str], bytes] | None = None,
) -> dict[str, Any]:
    """Download one GitHub Actions artifact and materialize the standard Results folder."""
    owner, repo, artifact_id = parse_run_ref(run_ref)
    archive_bytes = (fetcher or download_artifact_zip)(owner, repo, artifact_id, token)
    loaded_ids = materialize_results_zip(archive_bytes, output_dir)
    return {
        "index": str(store.index_path(output_dir)),
        "runs": loaded_ids,
        "run_indexes": {
            rid: str(store.run_index_path(output_dir, rid, must_exist=True)) for rid in loaded_ids
        },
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
