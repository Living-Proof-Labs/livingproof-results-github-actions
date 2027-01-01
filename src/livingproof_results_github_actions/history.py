# SPDX-License-Identifier: Apache-2.0
"""Prepare multi-run default-branch Results history and overlay higher revisions."""

from __future__ import annotations

import json
import os
import re
import shutil
import stat
import tempfile
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from functools import partial
from hashlib import sha256
from pathlib import Path
from typing import Any

from livingproof_results import (
    MAX_PAGE_LIMIT,
    Run,
    RunSnapshot,
    rebuild_index,
    run_ids,
    select_latest_snapshot,
    verify_run,
)

from livingproof_results_github_actions import adapter

HISTORY_WORKFLOW = "verify-and-report.yml"
RESULTS_PREFIX = "livingproof-results-"
DEFAULT_HISTORY_LIMIT = 20
MAX_HISTORY_LIMIT = 20
DEFAULT_BRANCH_HISTORY = "default-branch-history"
CURRENT_RESULTS = "current-results"
FALLBACK_RESULTS = "fallback-results"
DEFAULT_REVISION_EVENTS = ("workflow_dispatch",)

HistoryLoader = Callable[..., object]
JsonFetcher = Callable[[str, str], dict[str, Any]]
ZipFetcher = Callable[[str, str, str, str], bytes]
ArtifactLister = Callable[[str, str, str], Sequence[dict[str, Any]]]
RunFetcher = Callable[[str, str, int, str], dict[str, Any]]
RevisionValidator = Callable[[Run, Run], bool]


class HistoryPreparationError(ValueError):
    """A multi-run history could not be prepared or failed revision verification."""


class HistoryDownloadError(HistoryPreparationError):
    """A history artifact that GitHub listed could not be downloaded."""


@dataclass(frozen=True)
class OverlayResult:
    """Summary of runs written by :func:`overlay_revisions`."""

    runs: list[str]
    overlaid_runs: list[str]
    baseline_runs: list[str]


@dataclass(frozen=True)
class HistoryResult:
    """Summary of the prepared multi-run Results directory."""

    index: Path
    runs: list[str]
    overlaid_runs: list[str]
    baseline_runs: list[str]
    source: str
    limit: int
    count: int

    def to_dict(self) -> dict[str, Any]:
        """Serialize this result as a JSON-compatible dictionary."""
        return {
            "index": str(self.index),
            "runs": list(self.runs),
            "overlaid_runs": list(self.overlaid_runs),
            "baseline_runs": list(self.baseline_runs),
            "source": self.source,
            "limit": self.limit,
            "count": self.count,
        }


def _validate_limit(limit: int) -> int:
    if isinstance(limit, bool) or not isinstance(limit, int):
        raise HistoryPreparationError(f"History limit must be an integer, got {limit!r}.")
    if not 1 <= limit <= MAX_HISTORY_LIMIT:
        raise HistoryPreparationError(
            f"History limit must be between 1 and {MAX_HISTORY_LIMIT}, got {limit}."
        )
    return limit


def _producer_completed_successfully(run: object) -> bool:
    """Keep only producer workflow runs that completed successfully.

    A recorded FAIL verdict still completes the producer successfully because
    verification exits 0 for a recorded FAIL. Results uploaded by a producer
    that later failed, was cancelled, or is still running are not published
    history.
    """
    return (
        isinstance(run, dict)
        and run.get("status") == "completed"
        and run.get("conclusion") == "success"
    )


def successful_producers_only(fetch: JsonFetcher) -> JsonFetcher:
    """Drop unsuccessful producer runs from workflow-run listings.

    The filtered page keeps its original length with ineligible placeholder
    runs so pagination still reads every later page.
    """

    def filtered(url: str, token: str) -> dict[str, Any]:
        payload = fetch(url, token)
        runs = payload.get("workflow_runs") if isinstance(payload, dict) else None
        if not isinstance(runs, list):
            return payload
        kept = [run for run in runs if _producer_completed_successfully(run)]
        placeholders: list[dict[str, Any]] = [{"event": "merge_group"}] * (len(runs) - len(kept))
        return {**payload, "workflow_runs": kept + placeholders}

    return filtered


def _download_listed_artifact(
    owner: str,
    repo: str,
    artifact_id: str,
    token: str,
    *,
    zip_fetcher: ZipFetcher | None = None,
) -> bytes:
    """Download an artifact GitHub listed; its failure is never missing history."""
    fetch = zip_fetcher or adapter.download_artifact_zip
    try:
        return fetch(owner, repo, artifact_id, token)
    except FileNotFoundError as exc:
        raise HistoryDownloadError(
            f"History artifact {artifact_id} was listed but could not be downloaded."
        ) from exc


def load_default_branch_history(
    repo: str,
    output: Path,
    *,
    token: str,
    workflow: str = HISTORY_WORKFLOW,
    prefix: str = RESULTS_PREFIX,
    limit: int = DEFAULT_HISTORY_LIMIT,
    json_fetcher: JsonFetcher | None = None,
    zip_fetcher: ZipFetcher | None = None,
    notify_legacy: Callable[[str], None] | None = None,
) -> dict[str, Any]:
    """Load recent completed default-branch runs of ``workflow`` into ``output``."""
    valid_limit = _validate_limit(limit)
    owner, name = adapter.parse_owner_repo(repo)
    base_json = json_fetcher or adapter._github_get_json
    return adapter.load_workflow_artifact(
        owner,
        name,
        workflow,
        output,
        token,
        name_prefix=prefix,
        limit=valid_limit,
        json_fetcher=successful_producers_only(base_json),
        zip_fetcher=partial(_download_listed_artifact, zip_fetcher=zip_fetcher),
        notify_legacy=notify_legacy,
    )


def _keep_indexed_runs(results_dir: Path, *, limit: int | None = None) -> bool:
    """Drop any unlisted extra run staged by a legacy or custom ``limit + 1`` loader.

    Returns ``True`` when at least one dropped run ID sorts before the oldest listed
    run and the store holds at least ``limit`` listed runs, indicating older history
    existed even if ``index.json`` omitted ``more_available``.
    """
    index_file = results_dir / "index.json"
    try:
        st = index_file.lstat()
    except FileNotFoundError:
        return False
    if not stat.S_ISREG(st.st_mode):
        raise HistoryPreparationError(f"Expected regular file for index descriptor: {index_file}")
    try:
        data = json.loads(index_file.read_text(encoding="utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise HistoryPreparationError(
            f"Invalid JSON in index descriptor {index_file}: {exc}"
        ) from exc
    listed = {entry["id"] for entry in data.get("runs", [])}
    dropped: list[str] = []
    for run_id in run_ids(results_dir):
        if run_id not in listed:
            shutil.rmtree(results_dir / "runs" / run_id)
            dropped.append(run_id)
    if not dropped or not listed:
        return False
    if limit is not None and len(listed) < limit:
        return False
    oldest_listed = min(listed)
    return any(run_id < oldest_listed for run_id in dropped)


def _read_index_descriptor(results_dir: Path) -> tuple[int | None, dict[str, Any] | None, bool]:
    """Return ``(limit, source, more_available)`` from ``index.json`` when present."""
    index_file = results_dir / "index.json"
    try:
        st = index_file.lstat()
    except FileNotFoundError:
        return None, None, False
    if not stat.S_ISREG(st.st_mode):
        raise HistoryPreparationError(f"Expected regular file for index descriptor: {index_file}")
    try:
        data = json.loads(index_file.read_text(encoding="utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise HistoryPreparationError(
            f"Invalid JSON in index descriptor {index_file}: {exc}"
        ) from exc
    if not isinstance(data, dict):
        return None, None, False
    raw_limit = data.get("limit")
    parsed_limit = (
        raw_limit
        if isinstance(raw_limit, int) and not isinstance(raw_limit, bool) and raw_limit >= 1
        else None
    )
    raw_source = data.get("source")
    parsed_source = raw_source if isinstance(raw_source, dict) else None
    return parsed_limit, parsed_source, data.get("more_available") is True


def _saved_runs(results_dir: Path) -> list[str]:
    if not (results_dir / "index.json").is_file() or not (results_dir / "runs").is_dir():
        return []
    return list(run_ids(results_dir))


def _cap_runs(results_dir: Path, limit: int) -> None:
    """Keep at most the newest ``limit`` runs, using the ascending UUIDv7 ID order."""
    ids = _saved_runs(results_dir)
    if len(ids) <= limit:
        return
    _, existing_source, _ = _read_index_descriptor(results_dir)
    for run_id in ids[:-limit]:
        shutil.rmtree(results_dir / "runs" / run_id)
    rebuild_index(results_dir, limit=limit, source=existing_source, more_available=True)


def _current_runs(current_results: Path) -> list[str]:
    """Return run IDs saved in ``current_results``, or fail with an actionable error."""
    runs_dir = current_results / "runs"
    ids = (
        sorted(
            entry.name
            for entry in runs_dir.iterdir()
            if entry.is_dir() and not entry.name.startswith(".") and (entry / "run.json").is_file()
        )
        if runs_dir.is_dir()
        else []
    )
    if not ids:
        raise HistoryPreparationError(
            f"current-results {str(current_results)!r} does not exist or holds no saved runs. "
            "Pass a Results directory containing runs/<id>/run.json, or omit --current-results."
        )
    return ids


def _merge_current_results(
    current_results: Path,
    current_ids: Sequence[str],
    history: Path | None,
    work: Path,
    *,
    limit: int | None = None,
    extra_more: bool = False,
) -> Path:
    """Copy history and current Results into a new store; current runs win on collision.

    Neither ``current_results`` nor ``history`` is modified.
    """
    merged = work / "merged-results"
    (merged / "runs").mkdir(parents=True)
    current_set = set(current_ids)
    hist_source: dict[str, Any] | None = None
    hist_more = extra_more
    if history is not None:
        _, hist_source, desc_more = _read_index_descriptor(history)
        hist_more = hist_more or desc_more
        for run_id in _saved_runs(history):
            if run_id not in current_set:
                shutil.copytree(history / "runs" / run_id, merged / "runs" / run_id)
    for run_id in current_ids:
        shutil.copytree(current_results / "runs" / run_id, merged / "runs" / run_id)
    total_ids = sorted(entry.name for entry in (merged / "runs").iterdir() if entry.is_dir())
    dropped = False
    if limit is not None and len(total_ids) > limit:
        for run_id in total_ids[:-limit]:
            shutil.rmtree(merged / "runs" / run_id)
        total_ids = total_ids[-limit:]
        dropped = True
    more_available = (
        True if (dropped or (hist_more and limit is not None and len(total_ids) >= limit)) else None
    )
    rebuild_index(merged, limit=limit, source=hist_source, more_available=more_available)
    return merged


def select_history_results(
    repo: str,
    work: Path,
    *,
    token: str = "",
    fallback_results: Path | None = None,
    current_results: Path | None = None,
    history_workflow: str = HISTORY_WORKFLOW,
    results_prefix: str = RESULTS_PREFIX,
    limit: int = DEFAULT_HISTORY_LIMIT,
    loader: HistoryLoader | None = None,
    notify_legacy: Callable[[str], None] | None = None,
) -> tuple[Path, str]:
    """Load completed default-branch history, or select ``current_results`` / fallback.

    Returns ``(results_dir, source)`` where ``source`` is one of
    ``default-branch-history``, ``current-results``, or ``fallback-results``.
    Only a missing default-branch history (``FileNotFoundError`` from the loader)
    allows falling back to ``fallback_results`` or using ``current_results`` alone;
    any other load error, including :class:`HistoryDownloadError`, is raised.

    When ``current_results`` is given, its saved runs are merged into the loaded
    history (winning on a repeated run ID) without modifying the caller's
    directory, and ``fallback_results`` is not used.
    """
    valid_limit = _validate_limit(limit)
    adapter.parse_owner_repo(repo)
    current_ids = _current_runs(current_results) if current_results is not None else []
    loaded = work / "history-results"
    missing: Exception | None = None
    try:
        if loader is not None:
            loader(
                repo,
                loaded,
                workflow=history_workflow,
                prefix=results_prefix,
                limit=valid_limit,
            )
        else:
            load_default_branch_history(
                repo,
                loaded,
                token=token,
                workflow=history_workflow,
                prefix=results_prefix,
                limit=valid_limit,
                notify_legacy=notify_legacy,
            )
    except FileNotFoundError as exc:
        missing = exc

    if missing is None and _saved_runs(loaded):
        dropped_unlisted = _keep_indexed_runs(loaded, limit=valid_limit)
        if current_results is None:
            if len(_saved_runs(loaded)) > valid_limit:
                _cap_runs(loaded, valid_limit)
            elif dropped_unlisted:
                _, existing_source, desc_more = _read_index_descriptor(loaded)
                if not desc_more and len(_saved_runs(loaded)) >= valid_limit:
                    rebuild_index(
                        loaded,
                        limit=valid_limit,
                        source=existing_source,
                        more_available=True,
                    )
            return loaded, DEFAULT_BRANCH_HISTORY
        merged = _merge_current_results(
            current_results,
            current_ids,
            loaded,
            work,
            limit=valid_limit,
            extra_more=dropped_unlisted,
        )
        return merged, DEFAULT_BRANCH_HISTORY

    if current_results is not None:
        only_current = _merge_current_results(
            current_results, current_ids, None, work, limit=valid_limit
        )
        return only_current, CURRENT_RESULTS

    if fallback_results is not None and _saved_runs(fallback_results):
        if len(_saved_runs(fallback_results)) > valid_limit:
            capped = work / "fallback-results"
            shutil.copytree(fallback_results, capped)
            _cap_runs(capped, valid_limit)
            return capped, FALLBACK_RESULTS
        return fallback_results, FALLBACK_RESULTS

    raise HistoryPreparationError(
        "No default-branch Results history could be loaded and no fallback Results were used. "
        "Pass --current-results for the current run or --fallback-results to allow a fallback "
        "when no default-branch history exists yet."
    ) from missing


def _normalize_events(
    events: Sequence[str], *, param_name: str = "revision_events"
) -> tuple[str, ...]:
    if isinstance(events, (str, bytes)):
        raise HistoryPreparationError(
            f"{param_name} must be a sequence of event names, not a string."
        )
    normalized = tuple(events)
    if not normalized or any(not isinstance(e, str) or not e.strip() for e in normalized):
        raise HistoryPreparationError(f"{param_name} must include at least one non-empty event.")
    return normalized


def _dedupe_artifacts(artifacts: Sequence[dict[str, Any]]) -> list[dict[str, Any]]:
    """Deduplicate raw artifact records by positive ID, preferring non-expired entries."""
    by_id: dict[int, int] = {}
    result: list[dict[str, Any]] = []
    for artifact in artifacts:
        raw_id = artifact.get("id")
        if isinstance(raw_id, int) and not isinstance(raw_id, bool) and raw_id >= 1:
            idx = by_id.get(raw_id)
            if idx is None:
                by_id[raw_id] = len(result)
                result.append(artifact)
            elif result[idx].get("expired") and not artifact.get("expired"):
                result[idx] = artifact
        else:
            result.append(artifact)
    return result


def list_repository_artifacts(
    owner: str,
    repo: str,
    token: str,
    *,
    name: str | None = None,
    max_pages: int | None = None,
    json_fetcher: JsonFetcher | None = None,
) -> list[dict[str, Any]]:
    """List raw GitHub Actions artifact records, preserving ``digest`` and ``workflow_run``.

    Paginates until GitHub returns a partial page so retained revision artifacts
    past 3,000 entries are never silently omitted. If ``max_pages`` is set and
    more pages remain, raises :class:`HistoryPreparationError` instead of
    returning a truncated list.
    """
    from urllib.parse import quote

    if max_pages is not None and (isinstance(max_pages, bool) or max_pages < 1):
        raise HistoryPreparationError(f"max_pages must be a positive integer, got {max_pages!r}.")
    fetch = json_fetcher or adapter._github_get_json
    artifacts: list[dict[str, Any]] = []
    page_num = 1
    while True:
        url = (
            f"https://api.github.com/repos/{owner}/{repo}/actions/artifacts"
            f"?per_page={MAX_PAGE_LIMIT}&page={page_num}"
        )
        if name:
            url += f"&name={quote(name, safe='')}"
        payload = fetch(url, token)
        batch = payload.get("artifacts", [])
        artifacts.extend(batch)
        if len(batch) < MAX_PAGE_LIMIT:
            break
        if max_pages is not None and page_num >= max_pages:
            total_count = payload.get("total_count")
            if isinstance(total_count, int) and len(artifacts) >= total_count:
                break
            raise HistoryPreparationError(
                f"Artifact listing for {owner}/{repo} exceeded max_pages={max_pages}; "
                "refusing to return an incomplete candidate list."
            )
        page_num += 1
    return _dedupe_artifacts(artifacts)


def _complete_pages(
    url: str,
    field: str,
    token: str,
    fetch: JsonFetcher,
) -> list[dict[str, Any]]:
    """Require complete, consistent GitHub run or artifact pages."""
    items: list[dict[str, Any]] = []
    seen: set[int] = set()
    expected: int | None = None
    page = 1
    while True:
        payload = fetch(f"{url}?per_page={MAX_PAGE_LIMIT}&page={page}", token)
        total = payload.get("total_count")
        batch = payload.get(field)
        if (
            isinstance(total, bool)
            or not isinstance(total, int)
            or total < 0
            or not isinstance(batch, list)
            or len(batch) > MAX_PAGE_LIMIT
            or (expected is not None and expected != total)
        ):
            raise HistoryPreparationError(f"Inconsistent GitHub {field} pagination.")
        expected = total
        for item in batch:
            identity = item.get("id") if isinstance(item, dict) else None
            if (
                isinstance(identity, bool)
                or not isinstance(identity, int)
                or identity < 1
                or identity in seen
            ):
                raise HistoryPreparationError(f"Invalid or duplicate GitHub {field} identity.")
            seen.add(identity)
            items.append(item)
        if len(items) == expected:
            return items
        if len(items) > expected or len(batch) < MAX_PAGE_LIMIT:
            raise HistoryPreparationError(f"Incomplete GitHub {field} enumeration.")
        page += 1


def list_revision_workflow_artifacts(
    owner: str,
    repo: str,
    token: str,
    *,
    revision_workflow: str,
    revision_events: Sequence[str] = DEFAULT_REVISION_EVENTS,
    default_branch: str | None = None,
    json_fetcher: JsonFetcher | None = None,
) -> list[dict[str, Any]]:
    """List raw artifacts of trusted revision producers, never the whole repository.

    Page only the named workflow, then page artifacts of each successful trusted
    run. Do not apply server-side search filters that can cap results at 1,000.
    Retain raw artifact digests and workflow identities for independent overlay
    checks. An unavailable or incomplete enumeration is an error, not empty
    history.
    """
    from urllib.parse import quote

    workflow = revision_workflow.strip()
    prefix = ".github/workflows/"
    filename = workflow.removeprefix(prefix)
    if not workflow.startswith(prefix) or not filename or "/" in filename:
        raise HistoryPreparationError("revision_workflow must be a workflow file path.")
    events = _normalize_events(revision_events, param_name="revision_events")
    fetch = json_fetcher or adapter._github_get_json
    if default_branch is None:
        default_branch = adapter.resolve_default_branch(owner, repo, token, json_fetcher=fetch)
    root = f"https://api.github.com/repos/{owner}/{repo}/actions"
    runs = _complete_pages(
        f"{root}/workflows/{quote(filename, safe='')}/runs", "workflow_runs", token, fetch
    )
    artifacts: list[dict[str, Any]] = []
    artifact_ids: set[int] = set()
    for run in runs:
        if not is_trusted_workflow_run(
            run,
            repo=f"{owner}/{repo}",
            workflow=workflow,
            default_branch=default_branch,
            allowed_events=events,
        ):
            continue
        run_id = run["id"]
        for artifact in _complete_pages(
            f"{root}/runs/{run_id}/artifacts", "artifacts", token, fetch
        ):
            workflow_run = artifact.get("workflow_run")
            if not isinstance(workflow_run, dict) or workflow_run.get("id") != run_id:
                raise HistoryPreparationError("Revision artifact workflow run identity mismatch.")
            artifact_id = artifact["id"]
            if artifact_id in artifact_ids:
                raise HistoryPreparationError("Revision artifact appears under multiple runs.")
            artifact_ids.add(artifact_id)
            artifacts.append(artifact)
    return artifacts


def fetch_workflow_run(
    owner: str,
    repo: str,
    run_id: int,
    token: str,
    *,
    json_fetcher: JsonFetcher | None = None,
) -> dict[str, Any]:
    """Fetch metadata for one GitHub Actions workflow run."""
    fetch = json_fetcher or adapter._github_get_json
    url = f"https://api.github.com/repos/{owner}/{repo}/actions/runs/{run_id}"
    return fetch(url, token)


def is_trusted_workflow_run(
    run: dict[str, Any],
    *,
    repo: str,
    workflow: str,
    default_branch: str,
    allowed_events: Sequence[str] = DEFAULT_REVISION_EVENTS,
) -> bool:
    """Return True when ``run`` succeeded on ``default_branch`` from ``workflow`` in ``repo``."""
    events = _normalize_events(allowed_events, param_name="allowed_events")
    if not isinstance(run, dict):
        return False
    head_repo = run.get("head_repository")
    head_full_name = head_repo.get("full_name", "") if isinstance(head_repo, dict) else ""
    return (
        run.get("path") == workflow
        and run.get("event") in events
        and run.get("head_branch") == default_branch
        and isinstance(head_full_name, str)
        and head_full_name.casefold() == repo.casefold()
        and _producer_completed_successfully(run)
    )


def _snapshot_for_run(run_dir: Path) -> tuple[Run, RunSnapshot]:
    run = verify_run(run_dir)
    digest = sha256((run_dir / "run.json").read_bytes()).hexdigest()
    return run, RunSnapshot.from_manifest(run.manifest, manifest_sha256=digest)


def _verify_archive_digest(archive_bytes: bytes, artifact: dict[str, Any]) -> None:
    expected = artifact.get("digest")
    if not expected:
        return
    if not isinstance(expected, str) or not expected.startswith("sha256:"):
        raise HistoryPreparationError(
            f"Artifact {artifact.get('id')!r} has an unsupported digest format: {expected!r}."
        )
    actual = "sha256:" + sha256(archive_bytes).hexdigest()
    if actual != expected:
        raise HistoryPreparationError(
            f"Downloaded artifact {artifact.get('id')!r} does not match its GitHub digest."
        )


def _parse_positive_artifact_id(artifact: dict[str, Any]) -> int:
    raw = artifact.get("id")
    if isinstance(raw, bool):
        raise HistoryPreparationError(f"Invalid artifact ID: {raw!r}.")
    try:
        artifact_id = int(raw)  # type: ignore[arg-type]
    except (TypeError, ValueError) as exc:
        raise HistoryPreparationError(f"Invalid artifact ID: {raw!r}.") from exc
    if artifact_id < 1:
        raise HistoryPreparationError(f"Invalid artifact ID: {raw!r}.")
    return artifact_id


def _pair_artifacts_by_run_and_name(
    artifacts: Sequence[dict[str, Any]],
) -> dict[tuple[int, str], dict[str, Any]]:
    paired: dict[tuple[int, str], dict[str, Any]] = {}
    for artifact in artifacts:
        workflow_run = artifact.get("workflow_run")
        wf_run_id = workflow_run.get("id") if isinstance(workflow_run, dict) else None
        name = artifact.get("name")
        if isinstance(wf_run_id, int) and not isinstance(wf_run_id, bool) and isinstance(name, str):
            key = (wf_run_id, name)
            existing = paired.get(key)
            if existing is None or (existing.get("expired") and not artifact.get("expired")):
                paired[key] = artifact
    return paired


def find_revision_candidates(
    run_id: str,
    artifacts: Sequence[dict[str, Any]],
    *,
    repo: str,
    default_branch: str,
    revision_workflow: str,
    revision_events: Sequence[str] = DEFAULT_REVISION_EVENTS,
    artifact_prefix: str = RESULTS_PREFIX,
    paired_artifact_prefix: str = "",
    token: str = "",
    run_fetcher: RunFetcher | None = None,
    _run_cache: dict[int, dict[str, Any]] | None = None,
    _paired_map: dict[tuple[int, str], dict[str, Any]] | None = None,
) -> list[tuple[int, dict[str, Any], dict[str, Any] | None]]:
    """Find trusted higher-revision (``r2+``) artifacts for ``run_id``.

    Returns tuples of ``(rank, artifact, paired_artifact)``. When
    ``paired_artifact_prefix`` is non-empty, each matched ``r2+`` artifact must
    have a non-expired companion artifact ``<paired_artifact_prefix><run_id>-r<rank>``
    produced by the same workflow run.
    """
    workflow = revision_workflow.strip()
    if not workflow:
        raise HistoryPreparationError("revision_workflow cannot be empty.")
    events = _normalize_events(revision_events, param_name="revision_events")
    owner, name = adapter.parse_owner_repo(repo)
    fetch_run = run_fetcher or fetch_workflow_run
    run_cache = _run_cache if _run_cache is not None else {}
    deduped = _dedupe_artifacts(artifacts)
    paired = (
        _paired_map
        if _paired_map is not None
        else (_pair_artifacts_by_run_and_name(deduped) if paired_artifact_prefix else {})
    )
    pattern = re.compile(rf"{re.escape(artifact_prefix)}{re.escape(run_id)}-r([1-9][0-9]*)")
    found: list[tuple[int, dict[str, Any], dict[str, Any] | None]] = []
    for artifact in deduped:
        art_name = artifact.get("name")
        workflow_run = artifact.get("workflow_run")
        if not isinstance(art_name, str) or not isinstance(workflow_run, dict):
            continue
        match = pattern.fullmatch(art_name)
        if not match:
            continue
        rank = int(match.group(1))
        if rank < 2 or artifact.get("expired"):
            continue
        wf_run_id = workflow_run.get("id")
        if not isinstance(wf_run_id, int) or isinstance(wf_run_id, bool):
            continue
        if wf_run_id not in run_cache:
            run_cache[wf_run_id] = fetch_run(owner, name, wf_run_id, token)
        if not is_trusted_workflow_run(
            run_cache[wf_run_id],
            repo=repo,
            workflow=workflow,
            default_branch=default_branch,
            allowed_events=events,
        ):
            continue
        paired_artifact: dict[str, Any] | None = None
        if paired_artifact_prefix:
            paired_name = f"{paired_artifact_prefix}{run_id}-r{rank}"
            paired_artifact = paired.get((wf_run_id, paired_name))
            if paired_artifact is None or paired_artifact.get("expired"):
                raise HistoryPreparationError(
                    f"Revision artifact {art_name!r} has no retained paired artifact "
                    f"{paired_name!r}."
                )
        found.append((rank, artifact, paired_artifact))
    return found


def overlay_revisions(
    results_dir: Path,
    output_dir: Path,
    *,
    repo: str,
    token: str = "",
    revision_workflow: str = "",
    revision_events: Sequence[str] = DEFAULT_REVISION_EVENTS,
    paired_artifact_prefix: str = "",
    artifact_prefix: str = RESULTS_PREFIX,
    default_branch: str | None = None,
    artifacts: Sequence[dict[str, Any]] | None = None,
    artifact_lister: ArtifactLister | None = None,
    run_fetcher: RunFetcher | None = None,
    zip_fetcher: ZipFetcher | None = None,
    revision_validator: RevisionValidator | None = None,
    limit: int | None = None,
    source: dict[str, str] | None = None,
) -> OverlayResult:
    """Verify baseline runs and overlay trusted higher-revision (``r2+``) artifacts.

    When ``revision_workflow`` is empty, no external revision artifacts are
    queried; baseline runs are verified and copied into ``output_dir`` with a
    freshly rebuilt ``index.json``.
    """
    owner, name = adapter.parse_owner_repo(repo)
    if (
        output_dir.exists()
        or output_dir.is_symlink()
        or output_dir.resolve().is_relative_to(results_dir.resolve())
    ):
        raise HistoryPreparationError(
            "Use a new output directory outside the input results directory."
        )
    ids = list(run_ids(results_dir))
    if not ids:
        raise HistoryPreparationError("No saved runs found in the input results directory.")
    in_limit, in_source, in_more = _read_index_descriptor(results_dir)

    workflow = revision_workflow.strip()
    if not workflow and paired_artifact_prefix.strip():
        raise HistoryPreparationError(
            "paired_artifact_prefix requires revision_workflow to be set."
        )
    events = _normalize_events(revision_events, param_name="revision_events") if workflow else ()

    active_branch = default_branch
    cached_artifacts: list[dict[str, Any]] = []
    if workflow:
        if active_branch is None:
            active_branch = adapter.resolve_default_branch(owner, name, token)
        if artifacts is not None:
            cached_artifacts = _dedupe_artifacts(artifacts)
        elif artifact_lister is not None:
            cached_artifacts = _dedupe_artifacts(artifact_lister(owner, name, token))
        else:
            cached_artifacts = list_revision_workflow_artifacts(
                owner,
                name,
                token,
                revision_workflow=workflow,
                revision_events=events,
                default_branch=active_branch,
            )

    paired_map = (
        _pair_artifacts_by_run_and_name(cached_artifacts)
        if workflow and paired_artifact_prefix
        else {}
    )
    run_cache: dict[int, dict[str, Any]] = {}
    fetch_zip = zip_fetcher or adapter.download_artifact_zip

    overlaid: list[str] = []
    baseline_only: list[str] = []
    selected_folders: list[Path] = []
    with tempfile.TemporaryDirectory(prefix="livingproof-overlay-") as tmp_root:
        downloads = Path(tmp_root) / "downloads"
        downloads.mkdir()
        download_index = 0

        for run_id in ids:
            baseline_dir = results_dir / "runs" / run_id
            baseline_run, baseline_snapshot = _snapshot_for_run(baseline_dir)
            if not workflow:
                selected_folders.append(baseline_dir)
                baseline_only.append(run_id)
                continue

            choices: list[tuple[RunSnapshot, Path, Run]] = [
                (baseline_snapshot, baseline_dir, baseline_run)
            ]
            assert active_branch is not None
            for rank, artifact, _paired in find_revision_candidates(
                run_id,
                cached_artifacts,
                repo=repo,
                default_branch=active_branch,
                revision_workflow=workflow,
                revision_events=events,
                artifact_prefix=artifact_prefix,
                paired_artifact_prefix=paired_artifact_prefix,
                token=token,
                run_fetcher=run_fetcher,
                _run_cache=run_cache,
                _paired_map=paired_map,
            ):
                artifact_id = _parse_positive_artifact_id(artifact)
                archive_bytes = fetch_zip(owner, name, str(artifact_id), token)
                _verify_archive_digest(archive_bytes, artifact)
                extract_dir = downloads / f"{download_index}-{run_id}-r{rank}-{artifact_id}"
                download_index += 1
                folders = adapter._extract_run_folders(archive_bytes, extract_dir)
                if len(folders) != 1 or folders[0].name != run_id:
                    raise HistoryPreparationError(
                        f"Revision artifact {artifact.get('name')!r} must contain exactly "
                        f"runs/{run_id}/."
                    )
                candidate_run, state = _snapshot_for_run(folders[0])
                if (state.run_id, state.revision) != (run_id, rank):
                    raise HistoryPreparationError(
                        f"Revision artifact {artifact.get('name')!r} does not match its "
                        f"manifest ({state.run_id!r} r{state.revision})."
                    )
                choices.append((state, folders[0], candidate_run))

            winner = select_latest_snapshot(run_id, (state for state, _, _ in choices))
            if winner == baseline_snapshot:
                selected_folders.append(baseline_dir)
                baseline_only.append(run_id)
            else:
                winner_dir, winner_run = next(
                    (folder, run_obj) for state, folder, run_obj in choices if state == winner
                )
                if winner.revision <= baseline_snapshot.revision:
                    raise HistoryPreparationError(
                        f"Selected snapshot r{winner.revision} for {run_id!r} does not supersede "
                        f"baseline r{baseline_snapshot.revision}."
                    )
                if revision_validator is not None and not revision_validator(
                    baseline_run, winner_run
                ):
                    raise HistoryPreparationError(
                        f"Higher revision r{winner.revision} for run {run_id!r} failed validation."
                    )
                selected_folders.append(winner_dir)
                overlaid.append(run_id)

        output_dir.parent.mkdir(parents=True, exist_ok=True)
        staging = Path(tempfile.mkdtemp(dir=output_dir.parent, prefix=f".{output_dir.name}.tmp-"))
        try:
            adapter._save_all_or_none(staging, selected_folders)
            index_source = (
                source
                if source is not None
                else (in_source or {"kind": adapter.SOURCE_KIND, "location": f"{owner}/{name}"})
            )
            effective_limit = limit if limit is not None else in_limit
            effective_more = (
                True
                if (in_more and effective_limit is not None and len(ids) >= effective_limit)
                else None
            )
            rebuild_index(
                staging,
                limit=effective_limit,
                source=index_source,
                more_available=effective_more,
            )
            os.rename(staging, output_dir)
        except BaseException:
            shutil.rmtree(staging, ignore_errors=True)
            raise

    return OverlayResult(runs=ids, overlaid_runs=overlaid, baseline_runs=baseline_only)


def prepare_history(
    output: Path,
    *,
    repo: str,
    token: str = "",
    fallback_results: Path | None = None,
    current_results: Path | None = None,
    history_workflow: str = HISTORY_WORKFLOW,
    results_prefix: str = RESULTS_PREFIX,
    limit: int = DEFAULT_HISTORY_LIMIT,
    revision_workflow: str = "",
    revision_events: Sequence[str] = DEFAULT_REVISION_EVENTS,
    paired_artifact_prefix: str = "",
    default_branch: str | None = None,
    loader: HistoryLoader | None = None,
    artifacts: Sequence[dict[str, Any]] | None = None,
    artifact_lister: ArtifactLister | None = None,
    run_fetcher: RunFetcher | None = None,
    zip_fetcher: ZipFetcher | None = None,
    revision_validator: RevisionValidator | None = None,
    notify_legacy: Callable[[str], None] | None = None,
) -> HistoryResult:
    """Prepare a verified multi-run Results directory with optional revision overlay."""
    valid_limit = _validate_limit(limit)
    adapter.parse_owner_repo(repo)
    resolved_output = output.resolve()
    if output.exists() or output.is_symlink():
        raise HistoryPreparationError(
            f"Output directory {str(output)!r} already exists. Choose a new directory path."
        )
    for label, path in (
        ("fallback-results", fallback_results),
        ("current-results", current_results),
    ):
        if path is not None and resolved_output.is_relative_to(path.resolve()):
            raise HistoryPreparationError(
                f"Output directory {str(output)!r} must be outside {label} ({str(path)!r})."
            )

    with tempfile.TemporaryDirectory(prefix="livingproof-history-") as directory:
        selected_dir, source = select_history_results(
            repo,
            Path(directory),
            token=token,
            fallback_results=fallback_results,
            current_results=current_results,
            history_workflow=history_workflow,
            results_prefix=results_prefix,
            limit=valid_limit,
            loader=loader,
            notify_legacy=notify_legacy,
        )
        overlay = overlay_revisions(
            selected_dir,
            output,
            repo=repo,
            token=token,
            revision_workflow=revision_workflow,
            revision_events=revision_events,
            paired_artifact_prefix=paired_artifact_prefix,
            artifact_prefix=results_prefix,
            default_branch=default_branch,
            artifacts=artifacts,
            artifact_lister=artifact_lister,
            run_fetcher=run_fetcher,
            zip_fetcher=zip_fetcher,
            revision_validator=revision_validator,
            limit=valid_limit,
        )

    return HistoryResult(
        index=output / "index.json",
        runs=overlay.runs,
        overlaid_runs=overlay.overlaid_runs,
        baseline_runs=overlay.baseline_runs,
        source=source,
        limit=valid_limit,
        count=len(overlay.runs),
    )
