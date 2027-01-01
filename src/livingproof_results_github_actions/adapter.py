# SPDX-License-Identifier: Apache-2.0
"""Retrieve and stage GitHub Actions artifacts in the canonical Results folder layout."""

import hashlib
import json
import logging
import re
import stat
import sys
import tempfile
import time
import uuid
import zipfile
from collections.abc import Callable, Iterator
from io import BytesIO
from pathlib import Path, PurePosixPath
from typing import Any, NoReturn
from urllib.error import HTTPError, URLError
from urllib.parse import urlparse
from urllib.request import HTTPRedirectHandler, Request, build_opener

from livingproof_results import (
    DEFAULT_PAGE_LIMIT,
    MAX_PAGE_LIMIT,
    Page,
    RunSnapshot,
    StoreUnavailableError,
    VerifiedLegacyRunError,
    load_run,
    open_stored_run,
    rebuild_index,
    save_run,
    select_latest_snapshot,
    verify_history_run,
    verify_run,
)

# Whole-run Results archives are named livingproof-results-<run uuid>-r<revision>.
# The uploader never allocates revisions: every archive this adapter publishes is the
# run's initial accepted snapshot, r1. The name is a discovery hint, not the source of truth.
ARTIFACT_NAME_PREFIX = "livingproof-results-"
# The index.json descriptor's source kind for runs gathered from GitHub Actions artifacts.
SOURCE_KIND = "github-actions-artifacts"
INITIAL_REVISION = 1
_LOG = logging.getLogger(__name__)

REPO_PATTERN = re.compile(r"(?P<owner>[A-Za-z0-9_.-]+)/(?P<repo>[A-Za-z0-9_.-]+)")
REF_PATTERN = re.compile(
    r"(?P<owner>[A-Za-z0-9_.-]+)/(?P<repo>[A-Za-z0-9_.-]+)"
    r"(?:#|/artifacts/)(?P<artifact_id>[1-9][0-9]*)"
)
_CANONICAL_SNAPSHOT_NAME_RE = re.compile(
    r"^livingproof-results-"
    r"(?P<run_id>[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12})"
    r"-r(?P<revision>[0-9]+)$"
)

_TRANSIENT_HTTP_CODES = {429, 500, 502, 503, 504}
# Six zip attempts, pausing 2 + 4 + 8 + 16 + 30 = 60 seconds between them.
# Only the artifact zip GET retries. GitHub can 404 that URL for a few seconds
# after the artifact id already exists; a 404 from the workflow or artifact
# list APIs is a real miss and still fails on the first response. 429 and
# 500/502/503/504 are the transient codes already mapped to
# StoreUnavailableError. Other 4xx, such as 403, fail immediately.
_ARTIFACT_DOWNLOAD_ATTEMPTS = 6
_ARTIFACT_DOWNLOAD_BACKOFF_SECONDS = (2, 4, 8, 16, 30)


def _sleep(seconds: float) -> None:
    time.sleep(seconds)


def _artifact_zip_retries_status(code: int) -> bool:
    if code == 404:
        return True
    if code in {500, 502, 503, 504}:
        return True
    return code == 429


def _log_download_attempt(artifact_id: str, attempt: int, detail: str) -> None:
    print(
        (
            f"GitHub artifact {artifact_id} download attempt "
            f"{attempt}/{_ARTIFACT_DOWNLOAD_ATTEMPTS}: {detail}"
        ),
        file=sys.stderr,
        flush=True,
    )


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


def _read_github(url: str, token: str, *, accept: str) -> bytes:
    auth_token = _require_token(token)
    request = Request(
        url,
        headers={
            "Accept": accept,
            "Authorization": f"Bearer {auth_token}",
            "X-GitHub-Api-Version": "2022-11-28",
        },
    )
    with _open_request(request, timeout=60) as response:
        return response.read()


def _raise_terminal_http(exc: HTTPError, url: str) -> NoReturn:
    if exc.code == 404:
        raise FileNotFoundError(f"GitHub Actions resource not found ({url}).") from None
    rate_context: list[str] = []
    if exc.code in (403, 429):
        for header in ("X-RateLimit-Remaining", "X-RateLimit-Reset", "Retry-After"):
            value = str(exc.headers.get(header, "")) if exc.headers is not None else ""
            if re.fullmatch(r"[0-9]{1,12}", value):
                rate_context.append(f"{header}={value}")
    detail = f" ({', '.join(rate_context)})" if rate_context else ""
    if exc.code in _TRANSIENT_HTTP_CODES:
        raise StoreUnavailableError(
            f"GitHub Actions API temporarily unavailable (HTTP {exc.code}); retry later.{detail}"
        ) from None
    raise RuntimeError(f"GitHub Actions API request failed with HTTP {exc.code}.{detail}") from None


def _raise_terminal_transport(exc: URLError | TimeoutError) -> NoReturn:
    reason = getattr(exc, "reason", str(exc))
    raise StoreUnavailableError(
        f"GitHub Actions API unavailable ({reason}); retry later."
    ) from None


def _github_get(url: str, token: str, *, accept: str) -> bytes:
    """One GET. A 404 fails immediately; this path does not retry."""
    try:
        return _read_github(url, token, accept=accept)
    except HTTPError as exc:
        _raise_terminal_http(exc, url)
    except (URLError, TimeoutError) as exc:
        _raise_terminal_transport(exc)


def _github_get_json(url: str, token: str) -> dict[str, Any]:
    raw = _github_get(url, token, accept="application/vnd.github+json")
    return json.loads(raw.decode("utf-8"))


_MAX_RUN_PAGES = 30


def _is_pull_request_event(event: str) -> bool:
    return event.startswith("pull_request")


def resolve_default_branch(
    owner: str,
    repo: str,
    token: str,
    *,
    json_fetcher: Callable[[str, str], dict[str, Any]] | None = None,
) -> str:
    """Resolve the repository's default branch from ``GET /repos/{owner}/{repo}``."""
    fetch = json_fetcher or _github_get_json
    url = f"https://api.github.com/repos/{owner}/{repo}"
    payload = fetch(url, token)
    branch = payload.get("default_branch")
    if not isinstance(branch, str) or not branch.strip():
        raise ValueError(f"Repository {owner}/{repo} has no default_branch.")
    return branch.strip()


def _is_eligible_workflow_run(
    run: dict[str, Any],
    *,
    owner: str,
    repo: str,
    default_branch: str,
    include_pull_requests: bool,
    include_workflow_dispatch: bool = False,
) -> bool:
    """Select default-branch runs, with opt-in pull request and workflow_dispatch modes."""
    event = str(run.get("event") or "").strip()
    if not event or event == "merge_group":
        return False
    if _is_pull_request_event(event):
        return include_pull_requests
    head_repo = run.get("head_repository")
    if isinstance(head_repo, dict):
        full_name = head_repo.get("full_name")
        if (
            isinstance(full_name, str)
            and full_name.strip()
            and full_name.strip().casefold() != f"{owner}/{repo}".casefold()
        ):
            return False
    if event == "workflow_dispatch" and include_workflow_dispatch:
        head_branch = run.get("head_branch")
        return isinstance(head_branch, str) and bool(head_branch.strip())
    return run.get("head_branch") == default_branch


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


def _iter_workflow_run_artifacts(
    owner: str,
    repo: str,
    workflow: str,
    token: str,
    *,
    name_prefix: str | None = None,
    include_expired: bool = False,
    include_pull_requests: bool = False,
    include_workflow_dispatch: bool = False,
    default_branch: str | None = None,
    json_fetcher: Callable[[str, str], dict[str, Any]] | None = None,
) -> Iterator[list[dict[str, Any]]]:
    fetch = json_fetcher or _github_get_json
    if default_branch is None:
        default_branch = resolve_default_branch(owner, repo, token, json_fetcher=fetch)
    workflow_id = resolve_workflow_id(owner, repo, workflow, token, json_fetcher=fetch)

    for run_page in range(1, _MAX_RUN_PAGES + 1):
        runs_url = (
            f"https://api.github.com/repos/{owner}/{repo}/actions/workflows/"
            f"{workflow_id}/runs?per_page={MAX_PAGE_LIMIT}"
        )
        if run_page > 1:
            runs_url += f"&page={run_page}"
        runs_payload = fetch(runs_url, token)
        batch = runs_payload.get("workflow_runs", [])
        for run in batch:
            if not _is_eligible_workflow_run(
                run,
                owner=owner,
                repo=repo,
                default_branch=default_branch,
                include_pull_requests=include_pull_requests,
                include_workflow_dispatch=include_workflow_dispatch,
            ):
                continue
            run_id = run.get("id")
            run_items: list[dict[str, Any]] = []
            for art_page in range(1, _MAX_RUN_PAGES + 1):
                artifacts_url = (
                    f"https://api.github.com/repos/{owner}/{repo}/actions/runs/"
                    f"{run_id}/artifacts?per_page={MAX_PAGE_LIMIT}"
                )
                if art_page > 1:
                    artifacts_url += f"&page={art_page}"
                artifacts_payload = fetch(artifacts_url, token)
                art_batch = artifacts_payload.get("artifacts", [])
                for item in art_batch:
                    if not include_expired and item.get("expired", False):
                        continue
                    name = str(item.get("name", ""))
                    if name_prefix and not name.startswith(name_prefix):
                        continue
                    artifact_id = item.get("id")
                    run_items.append(
                        {
                            "id": artifact_id,
                            "name": name,
                            "run_ref": f"{owner}/{repo}#{artifact_id}",
                            "workflow_run_id": run_id,
                            "run_number": run.get("run_number"),
                            "event": run.get("event"),
                            "head_branch": run.get("head_branch"),
                            "head_sha": run.get("head_sha"),
                            "size_in_bytes": item.get("size_in_bytes"),
                            "created_at": item.get("created_at"),
                            "expires_at": item.get("expires_at"),
                            "expired": bool(item.get("expired", False)),
                        }
                    )
                if len(art_batch) < MAX_PAGE_LIMIT:
                    break
            if run_items:
                yield run_items
        if len(batch) < MAX_PAGE_LIMIT:
            break


def _collect_workflow_artifacts(
    owner: str,
    repo: str,
    workflow: str,
    token: str,
    *,
    name_prefix: str | None = None,
    include_expired: bool = False,
    include_pull_requests: bool = False,
    include_workflow_dispatch: bool = False,
    max_items: int | None = None,
    default_branch: str | None = None,
    json_fetcher: Callable[[str, str], dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    filtered: list[dict[str, Any]] = []
    for run_items in _iter_workflow_run_artifacts(
        owner,
        repo,
        workflow,
        token,
        name_prefix=name_prefix,
        include_expired=include_expired,
        include_pull_requests=include_pull_requests,
        include_workflow_dispatch=include_workflow_dispatch,
        default_branch=default_branch,
        json_fetcher=json_fetcher,
    ):
        filtered.extend(run_items)
        if max_items is not None and len(filtered) >= max_items:
            return filtered[:max_items]
    return filtered


def list_workflow_artifacts_page(
    owner: str,
    repo: str,
    workflow: str,
    token: str,
    *,
    name_prefix: str | None = None,
    include_expired: bool = False,
    include_pull_requests: bool = False,
    include_workflow_dispatch: bool = False,
    limit: int = DEFAULT_PAGE_LIMIT,
    offset: int = 0,
    json_fetcher: Callable[[str, str], dict[str, Any]] | None = None,
) -> Page[dict[str, Any]]:
    """List artifacts from default-branch runs of ``workflow`` with opt-in flags.

    Pass ``include_pull_requests=True`` to include pull request runs and
    ``include_workflow_dispatch=True`` to include same-repository
    ``workflow_dispatch`` runs from non-default refs.
    """
    valid_limit, valid_offset = _validate_pagination(limit, offset)
    filtered = _collect_workflow_artifacts(
        owner,
        repo,
        workflow,
        token,
        name_prefix=name_prefix,
        include_expired=include_expired,
        include_pull_requests=include_pull_requests,
        include_workflow_dispatch=include_workflow_dispatch,
        json_fetcher=json_fetcher,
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
    json_fetcher: Callable[[str, str], dict[str, Any]] | None = None,
) -> Page[dict[str, Any]]:
    """List GitHub Actions artifacts for ``owner/repo``, paging the GitHub listing itself.

    GitHub's ``name`` filter is an exact match, so a prefix is applied here, to every server
    page, before ``limit`` and ``offset``. An artifact that matches only on a later server page
    is therefore found. At most ``_MAX_RUN_PAGES`` server pages are read.
    """
    valid_limit, valid_offset = _validate_pagination(limit, offset)
    fetch = json_fetcher or _github_get_json
    filtered: list[dict[str, Any]] = []
    for server_page in range(1, _MAX_RUN_PAGES + 1):
        url = (
            f"https://api.github.com/repos/{owner}/{repo}/actions/artifacts"
            f"?per_page={MAX_PAGE_LIMIT}&page={server_page}"
        )
        artifacts = fetch(url, token).get("artifacts", [])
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
        if len(artifacts) < MAX_PAGE_LIMIT:
            break

    items = filtered[valid_offset : valid_offset + valid_limit]
    return Page(
        items=items,
        total=len(filtered),
        limit=valid_limit,
        offset=valid_offset,
    )


def download_artifact_zip(
    owner: str,
    repo: str,
    artifact_id: str,
    token: str,
    *,
    sleeper: Callable[[float], None] | None = None,
) -> bytes:
    """Download an artifact zip, retrying a just-uploaded 404 and transient failures.

    The zip URL is the only GET that retries. ``sleeper`` defaults to the
    module-level ``_sleep`` (``time.sleep``).
    """
    url = f"https://api.github.com/repos/{owner}/{repo}/actions/artifacts/{artifact_id}/zip"
    pause = _sleep if sleeper is None else sleeper
    accept = "application/vnd.github+json"
    for attempt in range(1, _ARTIFACT_DOWNLOAD_ATTEMPTS + 1):
        try:
            body = _read_github(url, token, accept=accept)
        except HTTPError as exc:
            if _artifact_zip_retries_status(exc.code) and attempt < _ARTIFACT_DOWNLOAD_ATTEMPTS:
                delay = _ARTIFACT_DOWNLOAD_BACKOFF_SECONDS[attempt - 1]
                _log_download_attempt(
                    artifact_id, attempt, f"HTTP {exc.code}; retrying in {delay}s"
                )
                pause(delay)
                continue
            _log_download_attempt(artifact_id, attempt, f"HTTP {exc.code}")
            if exc.code == 404 and _artifact_zip_retries_status(404):
                raise FileNotFoundError(
                    f"GitHub Actions artifact {artifact_id} was not found at {url} "
                    f"after {attempt} attempts."
                ) from None
            _raise_terminal_http(exc, url)
        except (URLError, TimeoutError) as exc:
            if attempt < _ARTIFACT_DOWNLOAD_ATTEMPTS:
                delay = _ARTIFACT_DOWNLOAD_BACKOFF_SECONDS[attempt - 1]
                reason = getattr(exc, "reason", str(exc))
                _log_download_attempt(
                    artifact_id,
                    attempt,
                    f"unavailable ({reason}); retrying in {delay}s",
                )
                pause(delay)
                continue
            _log_download_attempt(artifact_id, attempt, "unavailable")
            _raise_terminal_transport(exc)
        _log_download_attempt(artifact_id, attempt, "HTTP 200")
        return body
    raise AssertionError("artifact download retry loop exited without a result")


def _stored_run_ids(source_dir: Path) -> list[str]:
    """Return the name of every run folder under ``source_dir/runs/``, sorted.

    Read-only: ``index.json`` is neither trusted nor rewritten, so a run missing from a
    stale index is still found. Files and dot-named entries (such as the store's own
    ``.incoming-*`` staging folders) are not runs. Every folder returned is then loaded
    and verified by ``load_run``, so a folder that is not a valid run is refused, not skipped.
    """
    runs_dir = source_dir / "runs"
    if not runs_dir.is_dir():
        return []
    return sorted(
        entry.name
        for entry in runs_dir.iterdir()
        if entry.is_dir() and not entry.name.startswith(".")
    )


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


def initial_artifact_name(stage_dir: Path) -> str:
    """Return ``livingproof-results-<run uuid>-r1`` for the one run staged in ``stage_dir``.

    The UUID comes from the staged run's validated ``run.json`` (never a workflow or job
    ID, clock, or attempt). A stage that holds no run, or more than one, has no single
    run to name, so it is refused; pass an explicit artifact name for those.
    """
    run_ids = _stored_run_ids(stage_dir)
    if not run_ids:
        raise FileNotFoundError(f"No staged run found in {stage_dir / 'runs'}.")
    if len(run_ids) > 1:
        raise ValueError(
            f"The stage holds {len(run_ids)} runs, so it has no single run UUID to name the "
            "artifact. Stage one run with --run-id, or pass --artifact-name."
        )
    return _initial_name_for_run(stage_dir, run_ids[0])


def _initial_name_for_run(store_dir: Path, run_id: str) -> str:
    run = verify_run(store_dir / "runs" / run_id)
    if run.id != run_id:
        raise ValueError(f"Run folder {run_id!r} holds run {run.id!r} in run.json.")
    if run.manifest.get("revision", 1) != INITIAL_REVISION:
        raise ValueError("Pass an explicit artifact name when staging a later revision.")
    try:
        run_uuid = str(uuid.UUID(run.id))
    except ValueError:
        raise ValueError(f"Run id {run.id!r} is not a UUID.") from None
    return f"{ARTIFACT_NAME_PREFIX}{run_uuid}-r{INITIAL_REVISION}"


def stage_for_upload(
    source_dir: Path,
    stage_dir: Path,
    *,
    run_id: str | None = None,
    artifact_name: str | None = None,
) -> tuple[Path, str]:
    """Stage runs for upload and return the stage folder and the artifact name to upload it as.

    A non-blank ``artifact_name`` is a caller override and is used as given. Otherwise the
    name is ``livingproof-results-<run uuid>-r1`` from the staged run's validated
    ``run.json``. Without an override, a source that selects more than one run is refused
    before anything is staged.
    """
    override = (artifact_name or "").strip()
    if not override and run_id is None and len(_stored_run_ids(source_dir)) > 1:
        raise ValueError(
            "The source holds more than one run, so there is no single run UUID to name the "
            "artifact. Stage one run with --run-id, or pass --artifact-name."
        )
    if not override:
        available = _stored_run_ids(source_dir)
        if run_id is not None and run_id not in available:
            raise FileNotFoundError(f"Run {run_id!r} is not present in the source Results store.")
        selected = [run_id] if run_id is not None else available
        if selected:
            # Check the UUID, initial revision and stage isolation before copying.
            _initial_name_for_run(source_dir, selected[0])
            if set(_stored_run_ids(stage_dir)) - set(selected):
                raise ValueError("Choose a fresh stage directory for a default-named archive.")
    staged = stage_results(source_dir, stage_dir, run_id=run_id)
    return staged, override or initial_artifact_name(staged)


def _safe_archive_parts(name: str, info: zipfile.ZipInfo) -> tuple[str, ...]:
    parts = tuple(name.split("/"))
    if (
        "\\" in name
        or ":" in name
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
    source = {"kind": SOURCE_KIND, "location": f"{owner}/{repo}"}
    return {
        "index": str(rebuild_index(output_dir, source=source)),
        "runs": [folder.name for folder in stored],
        "manifests": {folder.name: str(folder / "run.json") for folder in stored},
    }


def _parse_canonical_snapshot_name(name: str) -> tuple[str, int] | None:
    match = _CANONICAL_SNAPSHOT_NAME_RE.match(name)
    if match is None:
        return None
    revision = int(match.group("revision"))
    if revision < 1:
        raise ValueError(
            f"Artifact name {name!r} has invalid revision r{revision}; revisions start at r1."
        )
    return match.group("run_id").lower(), revision


def _verify_archive_snapshots(
    archive_bytes: bytes,
    extract_dir: Path,
    *,
    artifact_name: str | None = None,
    recognize_legacy: bool = False,
) -> list[tuple[RunSnapshot, Path]]:
    canonical = _parse_canonical_snapshot_name(artifact_name) if artifact_name is not None else None
    folders = _extract_run_folders(archive_bytes, extract_dir)
    if not folders:
        raise ValueError("Artifact archive did not contain any run folders under runs/.")
    if canonical is not None and len(folders) != 1:
        raise ValueError(
            f"Artifact {artifact_name!r} matched canonical single-run naming but contained "
            f"{len(folders)} run folders."
        )

    snapshots: list[tuple[RunSnapshot, Path]] = []
    seen_run_ids: set[str] = set()
    for folder in folders:
        try:
            run = (
                verify_history_run(folder) if recognize_legacy and canonical else verify_run(folder)
            )
        except VerifiedLegacyRunError as legacy:
            if legacy.run_id != folder.name or (legacy.run_id, legacy.revision) != canonical:
                raise ValueError(
                    f"Artifact {artifact_name!r} does not match legacy run "
                    f"{legacy.run_id!r} revision r{legacy.revision} in folder {folder.name!r}."
                ) from None
            raise
        if run.id != folder.name:
            raise ValueError(f"Run folder {folder.name!r} holds run {run.id!r} in run.json.")
        manifest_sha256 = hashlib.sha256((folder / "run.json").read_bytes()).hexdigest()
        snap = RunSnapshot.from_manifest(run.manifest, manifest_sha256=manifest_sha256)
        if snap.run_id in seen_run_ids:
            raise ValueError(f"Run {snap.run_id!r} appears more than once in this archive.")
        seen_run_ids.add(snap.run_id)
        if canonical is not None and (snap.run_id.lower(), snap.revision) != canonical:
            expected_run_id, expected_revision = canonical
            raise ValueError(
                f"Artifact {artifact_name!r} resolved to run {snap.run_id!r} "
                f"revision r{snap.revision}, expected {expected_run_id!r} r{expected_revision}."
            )
        snapshots.append((snap, folder))
    return snapshots


def load_workflow_artifact(
    owner: str,
    repo: str,
    workflow: str,
    output_dir: Path,
    token: str,
    *,
    name_prefix: str | None = None,
    limit: int = 1,
    include_pull_requests: bool = False,
    include_workflow_dispatch: bool = False,
    json_fetcher: Callable[[str, str], dict[str, Any]] | None = None,
    zip_fetcher: Callable[[str, str, str, str], bytes] | None = None,
    notify_legacy: Callable[[str], None] | None = None,
) -> dict[str, Any]:
    """Load the newest ``limit`` distinct runs from historical runs of ``workflow``.

    Candidate archives are extracted into a temporary stage, verified, and grouped by
    run ID so the latest eligible revision per run is selected before applying ``limit``.
    Up to ``limit + 1`` distinct runs are scanned and verified so ``index.json``
    (written with ``limit=``, ``more_available=``, and the repository as ``source``,
    plus ``ref`` for the default branch when neither ``include_pull_requests`` nor
    ``include_workflow_dispatch`` is set) lists the newest ``limit`` distinct runs and
    records ``more_available: true`` when an older distinct run exists without saving
    that unlisted run into ``runs/``. The returned ``runs`` and ``manifests`` name only
    the runs the index lists.
    Default-branch discovery may omit a canonical artifact only after Results independently
    verifies it as unsupported v3; omissions are reported and never count toward the limit.
    """
    if limit < 1:
        raise ValueError("limit must be at least 1.")
    fetch = json_fetcher or _github_get_json
    default_branch = resolve_default_branch(owner, repo, token, json_fetcher=fetch)
    fetcher = zip_fetcher or download_artifact_zip

    with tempfile.TemporaryDirectory(prefix="livingproof-stage-") as stage_root:
        stage_path = Path(stage_root)
        candidates_by_run: dict[str, list[tuple[RunSnapshot, Path]]] = {}
        discovered_order: list[str] = []
        archive_index = 0
        legacy_digests: dict[tuple[str, int], str] = {}
        legacy_artifacts: list[str] = []

        for run_items in _iter_workflow_run_artifacts(
            owner,
            repo,
            workflow,
            token,
            name_prefix=name_prefix,
            include_pull_requests=include_pull_requests,
            include_workflow_dispatch=include_workflow_dispatch,
            default_branch=default_branch,
            json_fetcher=fetch,
        ):
            for item in run_items:
                artifact_name = str(item.get("name", ""))
                canonical = _parse_canonical_snapshot_name(artifact_name)
                if (
                    canonical is not None
                    and canonical[0] not in candidates_by_run
                    and len(discovered_order) >= limit + 1
                ):
                    continue
                _, _, artifact_id = parse_run_ref(item["run_ref"])
                archive_bytes = fetcher(owner, repo, artifact_id, token)
                extract_dir = stage_path / f"artifact-{archive_index}"
                archive_index += 1
                try:
                    verified = _verify_archive_snapshots(
                        archive_bytes,
                        extract_dir,
                        artifact_name=artifact_name,
                        recognize_legacy=not include_pull_requests
                        and not include_workflow_dispatch,
                    )
                except VerifiedLegacyRunError as legacy:
                    key = (legacy.run_id, legacy.revision)
                    digest = hashlib.sha256((legacy.folder / "run.json").read_bytes()).hexdigest()
                    if legacy_digests.setdefault(key, digest) != digest or any(
                        candidate.revision == legacy.revision
                        for candidate, _ in candidates_by_run.get(legacy.run_id, [])
                    ):
                        raise ValueError(
                            f"Conflicting snapshots for {key[0]!r} r{key[1]}."
                        ) from None
                    legacy_artifacts.append(f"{item['run_ref']} ({artifact_name})")
                    continue
                for snap, folder in verified:
                    if (snap.run_id, snap.revision) in legacy_digests:
                        raise ValueError(
                            f"Conflicting snapshots for {snap.run_id!r} r{snap.revision}."
                        )
                    run_candidates = candidates_by_run.setdefault(snap.run_id, [])
                    if not run_candidates:
                        discovered_order.append(snap.run_id)
                    run_candidates.append((snap, folder))
                    select_latest_snapshot(
                        snap.run_id, (candidate for candidate, _ in run_candidates)
                    )
            if len(discovered_order) >= limit + 1:
                break

        if not discovered_order:
            if legacy_artifacts:
                raise ValueError(
                    f"Only {len(legacy_artifacts)} verified but unsupported Results v3 "
                    "artifact(s) matched. No current History was saved. To include a run, "
                    "save a new result with current Results."
                )
            if not include_pull_requests and not include_workflow_dispatch:
                raise FileNotFoundError(
                    f"No active default-branch artifacts found for workflow {workflow!r} "
                    f"in {owner}/{repo}. Pass --include-pull-requests for pull request runs "
                    "or --include-workflow-dispatch for non-default branch workflow_dispatch runs."
                )
            if include_pull_requests and not include_workflow_dispatch:
                raise FileNotFoundError(
                    f"No active default-branch or pull request artifacts found for workflow "
                    f"{workflow!r} in {owner}/{repo}. Pass --include-workflow-dispatch to include "
                    "non-default branch workflow_dispatch runs."
                )
            if include_workflow_dispatch and not include_pull_requests:
                raise FileNotFoundError(
                    f"No active default-branch or workflow_dispatch artifacts found for workflow "
                    f"{workflow!r} in {owner}/{repo}. Pass --include-pull-requests to include "
                    "pull request runs."
                )
            raise FileNotFoundError(
                f"No active artifacts found for workflow {workflow!r} in {owner}/{repo}."
            )

        selected_folders: list[Path] = []
        # Still scanned up to limit + 1 above so legacy/conflict checks run on the extra
        # run, but only materialize the newest `limit` distinct runs into runs/.
        for run_id in discovered_order[:limit]:
            run_candidates = candidates_by_run[run_id]
            winner = select_latest_snapshot(run_id, (snap for snap, _ in run_candidates))
            winning_folder = next(folder for snap, folder in run_candidates if snap == winner)
            selected_folders.append(winning_folder)

        _save_all_or_none(output_dir, selected_folders)

    more_available = True if len(discovered_order) > limit else None
    source = {"kind": SOURCE_KIND, "location": f"{owner}/{repo}"}
    if not include_pull_requests and not include_workflow_dispatch:
        source["ref"] = default_branch
    index_file = rebuild_index(
        output_dir, limit=limit, source=source, more_available=more_available
    )
    for artifact in legacy_artifacts:
        (notify_legacy or _LOG.warning)(
            f"Omitted verified but unsupported Results v3 artifact {artifact} from History; "
            "the original artifact is unchanged."
        )
    index = json.loads(index_file.read_text(encoding="utf-8"))
    listed = {entry["id"] for entry in index["runs"]}
    runs = [run_id for run_id in discovered_order[:limit] if run_id in listed]
    return {
        "index": str(index_file),
        "runs": runs,
        "manifests": {run_id: str(output_dir / "runs" / run_id / "run.json") for run_id in runs},
        "limit": index["limit"],
        "more_available": index["more_available"],
        "source": index["source"],
    }
