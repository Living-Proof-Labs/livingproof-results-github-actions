# livingproof-results-github-actions

Status: design only. Agreed in discussion on 2026-12-07 and not yet approved to build. Nothing described here is built, released or installable.

## Scope

Save a result folder as an artifact on the current GitHub Actions run. List and retrieve saved runs, then cache the same folder locally.

## Technology

GitHub Actions artifacts and GitHub API.

## Role in Living Proof

This repository will be the first non-filesystem store for Results. It will save a result folder as an artifact on the current GitHub Actions run, and bring saved runs back down into the standard results folder layout. Nothing downstream will read artifacts directly. Everything will read the folder this adapter pulls into.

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

- **Store adapter** (to implement): the push and pull interface from Results, keyed by run id, so repeating a push or pull will be safe. Push will upload the folder's new runs as an artifact on the current workflow run, from the workflow. Pull will be this package's `load` command (#1).
- **Conformance** (to consume): the planned Results conformance test. Pull into an empty folder, and the result must validate against the folder-layout schema.
- **Folder layout and run result** (to consume): carried unchanged. Each run is a whole folder, `runs/<id>/run.json` plus the evidence files that `run.json` lists by relative path, SHA-256 and media type. This adapter moves run folders whole with the Results `save_run` and `load_run` API, verifies every one before storing it, and will never edit or reshape a run file.

Credentials will be supplied by the caller and will never be logged.

## Relationships

Implements [Results](https://github.com/Living-Proof-Labs/livingproof-results). [Verify Action](https://github.com/Living-Proof-Labs/verify-action) writes; [Report Action](https://github.com/Living-Proof-Labs/report-action) reads through this adapter.

In the planned design:

- [Results](https://github.com/Living-Proof-Labs/livingproof-results) will define the contract this adapter implements.
- [Verify Action](https://github.com/Living-Proof-Labs/verify-action) will push newly filed runs after verification, as an artifact on its own workflow run.
- [Report Action](https://github.com/Living-Proof-Labs/report-action) will pull runs into a folder before assembly.
- [Living Proof](https://github.com/Living-Proof-Labs/livingproof) will be the coordinator. It discovers this package's command through the `livingproof.commands` Python entry point ([plugin docs](https://github.com/Living-Proof-Labs/livingproof/blob/main/docs/plugins.md)), so it runs as `livingproof results-github-actions`. It will run the steps in order and refuse contract versions that don't match. This package will never import the umbrella CLI, and CI workflows will call the same commands.

The Actions will stay thin wrappers that call this package's tested code. Ports to GitLab or CircleCI will need only a new wrapper, or a new adapter for a different store.

### Push and pull with artifacts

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

These were agreed in discussion on 2026-12-07. They are the intended design. None of it is built yet.

- **The results folder is the interface.** It will also be the default store, using only the filesystem: one `runs/<id>/` folder per run, holding `run.json` and that run's evidence files, plus an `index.json` derived from the runs. Each `index.json` entry is `{id, verdict, trial, started_at, manifest}`, where `manifest` is the run's `runs/<id>/run.json` path. Results code will build and rebuild `index.json` from `runs/`, and both pull and assemble will call it. Because the index can be rebuilt at any time, it will never be the source of truth.
- **Each run will have a UUIDv7 id.** UUIDv7 ids are ordered by time, so runs will sort without a lookup. A run file will say what ran and its provenance, but never where it is stored. The results tool will turn the id into a location.
- **Adapters will push and pull.** Every non-filesystem store will be an adapter with two jobs: push a folder's new runs up, and pull runs back down into the same folder layout. Both will be keyed by id, so repeating either will be safe.
- **The viewer will be static.** The viewer and the evaluator views will be static files in the Living Proof image, delivered as release tarballs rather than npm packages. An assemble step, run through the `livingproof` CLI, will copy them and the results folder into one directory, and will call Results code to write `index.json`. The CLI will serve that directory over HTTP for local viewing, because a browser can't fetch JSON over `file://`. The report Action will publish the same directory to Pages. There will be no server-side code.
- **Verify and report will be separate.** Verify will be read-only, and report will deploy Pages. Workflows will never request `pull-requests: write`, and results will never go into PR comments.
- **CI wrappers will stay thin.** CI integrations will only call tested package code, because they will be rewritten for GitLab, CircleCI and others. Contracts will ship as versioned packages with JSON Schemas. The `livingproof` coordinator will refuse mismatched contract versions. (It has no version check today.)

The standing org rule also applies: `>=` floors state true minimums, and only `uv.lock` moves.
