# livingproof-results-github-actions

Status: released on PyPI as [livingproof-results-github-actions](https://pypi.org/project/livingproof-results-github-actions/) 2.x ([Releases](https://github.com/Living-Proof-Labs/livingproof-results-github-actions/releases)). Commands: `stage`, `list`, `load`, `prepare-history` and `export-junit`. The stage-and-upload [action.yml](https://github.com/Living-Proof-Labs/livingproof-results-github-actions/blob/main/action.yml) runs stage, then actions/upload-artifact. The [prepare-history/action.yml](https://github.com/Living-Proof-Labs/livingproof-results-github-actions/blob/main/prepare-history/action.yml) composite action prepares multi-run default-branch history with optional current-run merge, fallback, and higher-revision (r2+) overlay. The [export-junit/action.yml](https://github.com/Living-Proof-Labs/livingproof-results-github-actions/blob/main/export-junit/action.yml) composite action exports verified run folders from the current execution as a separate non-blocking JUnit XML artifact, job summary, and optional Check run (delegating verification and XML rendering to livingproof-results). It implements the Results store adapter contract ([Results](https://github.com/Living-Proof-Labs/livingproof-results#contracts)).

## Scope

Save a result folder as an artifact on the current GitHub Actions run. List and retrieve saved runs, prepare capped default-branch histories with optional higher-revision overlays, and cache the same folder locally.

## Technology

GitHub Actions artifacts and GitHub API.

## Role in Living Proof

This repository is the GitHub Actions artifact store for Results. It saves a result folder as an artifact on the current GitHub Actions run, and brings saved runs back down into the standard results folder layout. Nothing downstream will read artifacts directly. Everything will read the folder this adapter pulls into.

```mermaid
flowchart LR
    V["Verifier<br/>runs a trial"] -->|writes| J["Run folder<br/>run.json and evidence"]
    J -->|files| R["Results tool"]
    R -->|"runs/id/"| F[("Results folder")]
    F <-->|"push and pull"| A["Store adapters<br/>such as GitHub artifacts"]
    F -->|copied by| S["Assemble<br/>one static directory"]
    W["Viewer and<br/>evaluator views"] -->|copied by| S
    S -->|"served locally or<br/>published to Pages"| B["Browser"]
    classDef here fill:#ffe08a,stroke:#b8860b,stroke-width:3px,color:#000
    class A here
```

*Highlighted: this repository's part.*

## Contracts

- **Store adapter** (released): whole run folders move through the Results [`save_run` and `load_run`](https://github.com/Living-Proof-Labs/livingproof-results#contracts) store API, with pagination and `StoreUnavailableError`. There is no `push` command. Push is the composite [action.yml](https://github.com/Living-Proof-Labs/livingproof-results-github-actions/blob/main/action.yml): it runs `stage`, then [`actions/upload-artifact`](https://github.com/actions/upload-artifact). Inputs are `source`, `run-id`, `artifact-name`, `retention-days`, `stage-dir` and `package-source`. `package-source` is deprecated and will be removed in a later release. Leave it empty so the action installs from its own checkout and lock. Overrides keep the legacy name when no name is supplied, and use only the legacy CLI arguments. Each default staging directory is fresh. By default the archive is named `livingproof-results-<run uuid>-r1`: the UUID is the run's `id` from the staged, validated `run.json` (never a workflow or job ID), and `r1` marks the run's initial accepted snapshot. The archive's contents and filenames are unchanged, and the action never overwrites an archive that is already published under that name. A name you pass in `artifact-name` is used as given, and archives with older names still list and load. A source that holds more than one run needs `run-id` or `artifact-name`, because one archive has one run UUID. The name is a discovery hint verified against each extracted snapshot's `run.json` metadata. Outputs are `stage-dir`, `artifact-name` and `artifact-id`. Pull is `load` (`owner/repo#artifact_id`, or `owner/repo` with `--workflow`). `list` lists artifacts (`--workflow`, `--prefix`, `--include-pull-requests`, `--include-workflow-dispatch`, `--json`, and paging with `--limit` and `--offset`). Without `--workflow`, `list` reads every page of GitHub's artifact listing (up to 30 pages of 100) and applies `--prefix` to each, because GitHub's own `name` filter is an exact match; so an artifact that matches only on a later page, such as `--prefix livingproof-results-<run uuid>-r`, is still found, and `--limit` and `--offset` then page the matches. With `--workflow`, `list` and `load` filter by the repository's `default_branch` before applying `--limit` and `--offset`, keeping runs produced on that branch (such as `push`, `workflow_dispatch`, and `schedule`) and excluding pull request, `merge_group`, non-default branch, and fork runs unless `--include-pull-requests` (or `include_pull_requests=True`) is passed for pull request runs or `--include-workflow-dispatch` (or `include_workflow_dispatch=True`) is passed for same-repository `workflow_dispatch` runs on non-default refs (branches or tags). For `--include-workflow-dispatch`, fork runs, `merge_group`, blank `head_branch`, and other non-default-branch events stay excluded. Explicit single-artifact retrieval (`owner/repo#artifact_id`) always loads that exact revision directly and preserves destination collision checks. `load` writes `index.json` with the livingproof-results descriptor (4.4.0 or later, 4.11.0+ for recording `more_available: true` without an unlisted run, and 4.12.0+ as this package's floor). `source` is `{"kind": "github-actions-artifacts", "location": "<owner>/<repo>"}`, and adds `"ref": "<default branch>"` for a `--workflow` load without `--include-pull-requests` or `--include-workflow-dispatch`, because then every run came from that branch. With `--workflow`, `load` verifies candidate archives, rejects mismatched or conflicting revisions without silently replacing an existing snapshot, selects only the latest verified revision per run ID before applying `--limit`, keeps each selected run under its stable `runs/<run uuid>/run.json` path, and scans until up to `--limit` + 1 distinct runs are verified. When an older distinct run exists beyond `--limit`, it is verified to confirm `more_available: true` but not saved under `runs/`, and the index lists the newest `--limit` distinct runs with `limit` set and `more_available: true` (requiring `livingproof-reporter` 5.18.0+ to preserve `more_available: true` when assembling the output). Fewer distinct runs than the limit, or exactly the limit, gives `more_available: false`. A direct `owner/repo#artifact_id` load writes `limit: null`. `load --json` also reports `limit`, `more_available` and `source`, and its `runs` and `manifests` name only the runs the index lists. The token comes from `GH_TOKEN` or `GITHUB_TOKEN` and is never logged ([tests/test_cli.py](https://github.com/Living-Proof-Labs/livingproof-results-github-actions/blob/main/tests/test_cli.py)). A workflow that loads artifacts needs `actions: read`.
- **History preparation and revision overlay** ([src/livingproof_results_github_actions/history.py](https://github.com/Living-Proof-Labs/livingproof-results-github-actions/blob/main/src/livingproof_results_github_actions/history.py)): `prepare-history` (and [prepare-history/action.yml](https://github.com/Living-Proof-Labs/livingproof-results-github-actions/blob/main/prepare-history/action.yml)) loads completed, successful default-branch runs of `--history-workflow` (default `verify-and-report.yml`) with `--results-prefix` (default `livingproof-results-`), capping to `--limit` (1–20, default 20). Listed artifact download failures raise `HistoryDownloadError` instead of falling back as missing history. Passing `--current-results` merges the current run into the loaded history without mutating it (winning on repeated run IDs), or publishes it alone when no default-branch history exists yet. Passing `--fallback-results` allows a fallback only when no default-branch history exists and `--current-results` is omitted. Passing `--revision-workflow` overlays trusted `r2+` artifacts (checking workflow path, allowed events, default branch, same repository, `status == "completed"`, `conclusion == "success"`, optional `--paired-artifact-prefix`, archive SHA-256 digest when GitHub supplies one, safe zip entry names, and `RunSnapshot` verification), writes the result atomically, and rebuilds `index.json`. The Python API also exposes `select_history_results`, `overlay_revisions`, `prepare_history`, `find_revision_candidates`, `is_trusted_workflow_run`, `list_repository_artifacts`, and `successful_producers_only` so downstream tools can compose their own post-processing (such as attaching evaluator outputs or rendering reports).
- **Scenario JUnit XML export** ([src/livingproof_results_github_actions/junit.py](https://github.com/Living-Proof-Labs/livingproof-results-github-actions/blob/main/src/livingproof_results_github_actions/junit.py)): `export-junit` (and [export-junit/action.yml](https://github.com/Living-Proof-Labs/livingproof-results-github-actions/blob/main/export-junit/action.yml)) delegates verified run-folder reading, correlation keys, outcome mapping, and XML rendering to `livingproof-results` 4.12.0+ without reading `index.json`, regrading runs, or altering saved Results. It writes a bounded, escaped Markdown summary for `GITHUB_STEP_SUMMARY`, uploads the XML as a separate artifact using default repository retention, and optionally publishes a non-blocking GitHub Check run via `dorny/test-reporter` (`fail-on-error: false`; requires `checks: write` on the calling job when `publish-check` is `'true'`, or set `publish-check: 'false'` for read-only jobs).
- **Conformance** (consumed): [`livingproof-results verify`](https://github.com/Living-Proof-Labs/livingproof-results#conformance-check). [tests/test_adapter.py](https://github.com/Living-Proof-Labs/livingproof-results-github-actions/blob/main/tests/test_adapter.py) runs it on the loaded run folder, `runs/<id>/`, after a stage-then-load round trip of [fixtures/local](https://github.com/Living-Proof-Labs/livingproof-results-github-actions/blob/main/fixtures/local/). [.github/workflows/verify.yml](https://github.com/Living-Proof-Labs/livingproof-results-github-actions/blob/main/.github/workflows/verify.yml) runs that same check in `verify-fixture-load`.
- **Folder layout and run result** (to consume): carried unchanged. Each run is a whole folder, `runs/<id>/run.json` plus the evidence files that `run.json` lists by relative path, SHA-256 and media type. This adapter moves run folders whole with the Results `save_run` and `load_run` API, verifies every one before storing it, and does not edit or reshape a run file.

## Usage

The commands are [src/livingproof_results_github_actions/cli.py](https://github.com/Living-Proof-Labs/livingproof-results-github-actions/blob/main/src/livingproof_results_github_actions/cli.py). `list`, `load`, and `prepare-history` read `GH_TOKEN` or `GITHUB_TOKEN`. With `--workflow`, `list` and `load` return only default-branch runs unless `--include-pull-requests` or `--include-workflow-dispatch` is specified; `load owner/repo#artifact_id` continues to download any specific artifact directly.

```console
livingproof-results-github-actions stage --source fixtures/local --output stage --json   # artifact_name: livingproof-results-<run uuid>-r1
livingproof-results-github-actions list owner/repo --workflow verify.yml --prefix livingproof-results --json
livingproof-results-github-actions list owner/repo --workflow verify.yml --prefix livingproof-results --include-pull-requests --json
livingproof-results-github-actions list owner/repo --workflow scenarios.yml --prefix livingproof-results --include-workflow-dispatch --json
livingproof-results-github-actions load owner/repo#artifact_id --output results
livingproof-results-github-actions load owner/repo --workflow verify.yml --output results
livingproof-results-github-actions load owner/repo --workflow verify.yml --include-pull-requests --output results
livingproof-results-github-actions load owner/repo --workflow scenarios.yml --include-workflow-dispatch --output results
livingproof-results-github-actions prepare-history --repo owner/repo --output history --json
livingproof-results-github-actions prepare-history --repo owner/repo --output history --current-results current --revision-workflow .github/workflows/revision.yml --json
livingproof-results-github-actions export-junit --results-dir results --out artifacts/scenarios.xml --json
livingproof-results verify results/runs/<id>
```

### Older Results in default-branch History

A canonical single-run v3 artifact is reported on standard error and omitted only
if its original manifest and evidence pass the released v3 contract. For example,
`load --workflow verify.yml --json` still writes JSON on standard output and
continues to search past that artifact for recent current runs. A v3 run is not
rewritten, saved into current History, or counted toward the History limit.

Corrupt evidence, conflicting snapshots, and names that disagree with an
artifact's contents are still errors. If every candidate is an unsupported v3
run, the command fails without saving a History. Loading an explicit artifact ID
or opting into pull request runs retains strict current-format validation.

In a workflow, [action.yml](https://github.com/Living-Proof-Labs/livingproof-results-github-actions/blob/main/action.yml) is the push step. [.github/workflows/verify.yml](https://github.com/Living-Proof-Labs/livingproof-results-github-actions/blob/main/.github/workflows/verify.yml) runs that action on [fixtures/local](https://github.com/Living-Proof-Labs/livingproof-results-github-actions/blob/main/fixtures/local/), then the `verify-fixture-load` job lists and loads the uploaded artifact. That job's permission is `actions: read`.

## Relationships

Implements [Results](https://github.com/Living-Proof-Labs/livingproof-results). [Verify Action](https://github.com/Living-Proof-Labs/verify-action) names this store in its README and does not call it: its action runs `livingproof verifier run` and writes a local results folder. [Report Action](https://github.com/Living-Proof-Labs/report-action) does not name this store. Push from Verify Action and pull from Report Action stay planned.

In the planned design:

- [Results](https://github.com/Living-Proof-Labs/livingproof-results) defines `save_run` and `load_run`, pagination and `StoreUnavailableError`. Its README names the store adapter contract this package implements.
- [Verify Action](https://github.com/Living-Proof-Labs/verify-action) will push newly filed runs after verification, as an artifact on its own workflow run.
- [Report Action](https://github.com/Living-Proof-Labs/report-action) will pull runs into a folder before assembly.
- [Living Proof](https://github.com/Living-Proof-Labs/livingproof) will be the coordinator. This package registers `results-github-actions` on the `livingproof.commands` entry point ([plugin docs](https://github.com/Living-Proof-Labs/livingproof/blob/main/docs/plugins.md)), which [tests/test_wheel_install.py](https://github.com/Living-Proof-Labs/livingproof-results-github-actions/blob/main/tests/test_wheel_install.py) checks, so the coordinator can run it as `livingproof results-github-actions`. The coordinator will run the steps in order and refuse contract versions that don't match. It has no version check today. This package does not import the umbrella CLI. CI calls these commands directly.

The action is a thin wrapper that calls this package's tested code. Ports to GitLab or CircleCI will need only a new wrapper, or a new adapter for a different store.

### Push and pull with artifacts

The diagram is the planned shape: Verify Action pushes, and `load` pulls. Today, push is [action.yml](https://github.com/Living-Proof-Labs/livingproof-results-github-actions/blob/main/action.yml), and the workflow that exercises it is [verify.yml](https://github.com/Living-Proof-Labs/livingproof-results-github-actions/blob/main/.github/workflows/verify.yml).

```mermaid
sequenceDiagram
    participant F as Results folder
    participant W as Verify Action workflow
    participant G as This adapter
    participant A as GitHub artifacts
    Note over F,A: Push, from the workflow
    W->>F: collect the new runs
    W->>A: upload them as an artifact on the current run
    Note over F,A: Pull, with the load command
    G->>A: list and download the selected artifact
    G->>F: verify each run folder, then save it to runs/id/
    G->>F: Results rebuilds index.json
```

## Design decisions

These were agreed in discussion on 2026-12-07. They are the intended design. The commands, the stage-and-upload action, token handling and the `livingproof.commands` entry point are released. The static viewer, assemble, the Report Action and the coordinator version check are not built.

- **The results folder is the interface.** It will also be the default store, using only the filesystem: one `runs/<id>/` folder per run, holding `run.json` and that run's evidence files, plus an `index.json` derived from the runs. Each `index.json` entry is `{id, verdict, trial, started_at, manifest}`, where `manifest` is the run's `runs/<id>/run.json` path. Results code will build and rebuild `index.json` from `runs/`. Pull calls it, and assemble will call it. Because the index can be rebuilt at any time, it will never be the source of truth.
- **Each run will have a UUIDv7 id.** UUIDv7 ids are ordered by time, so runs will sort without a lookup. A run file will say what ran and its provenance, but never where it is stored. The results tool will turn the id into a location.
- **Adapters will push and pull.** Every non-filesystem store will be an adapter with two jobs: push a folder's new runs up, and pull runs back down into the same folder layout. Both will be keyed by id, so repeating either will be safe.
- **The viewer will be static.** The viewer and the evaluator views will be static files in the Living Proof image, delivered as release tarballs rather than npm packages. An assemble step, run through the `livingproof` CLI, will copy them and the results folder into one directory, and will call Results code to write `index.json`. The CLI will serve that directory over HTTP for local viewing, because a browser can't fetch JSON over `file://`. The report Action will publish the same directory to Pages. There will be no server-side code.
- **Verify and report will be separate.** Verify will be read-only, and report will deploy Pages. Workflows will never request `pull-requests: write`, and results will never go into PR comments.
- **CI wrappers will stay thin.** CI integrations only call tested package code, because they will be rewritten for GitLab, CircleCI and others. Contracts will ship as versioned packages with JSON Schemas. The `livingproof` coordinator will refuse mismatched contract versions. (It has no version check today.)

The standing org rule also applies: `>=` floors state true minimums, and only `uv.lock` moves.
