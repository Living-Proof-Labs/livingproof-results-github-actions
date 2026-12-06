# livingproof-results-github-actions

## Scope

Save a result folder as an artifact on the current GitHub Actions run. List and retrieve saved runs, then cache the same folder locally.

## Technology

GitHub Actions artifacts and GitHub API.

## Role in Living Proof

This repository is the first non-filesystem store for Results. It stores runs as GitHub Actions artifacts and brings them back down into the standard results folder layout. Nothing downstream ever reads artifacts directly. Everything reads the folder this adapter pulls into.

```mermaid
flowchart LR
    V["Verifier<br/>runs a trial"] -->|writes| J["Run JSON<br/>one file per run"]
    J -->|files| R["Results tool"]
    R -->|"runs/id.json"| F[("Results folder")]
    F <-->|"push and pull"| A["Store adapters<br/>such as GitHub artifacts"]
    F -->|copied by| S["Assemble<br/>one static directory"]
    W["Viewer and<br/>evaluator views"] -->|copied by| S
    S -->|"served locally or<br/>published to Pages"| B["Browser"]
    classDef here fill:#ffe08a,stroke:#b8860b,stroke-width:3px,color:#000
    class A here
```

*Highlighted: this repository's part.*

## Contracts

- **Store adapter** (implemented): the push and pull interface from Results, keyed by run id, so repeating a push or pull is safe.
- **Conformance** (consumed): the Results conformance test. Pull into an empty folder, and the result validates against the folder-layout schema.
- **Folder layout and run result** (consumed): carried unchanged. This adapter never edits or reshapes a run file.

Credentials are supplied by the caller and are never logged.

## Connections

- [Results](https://github.com/Living-Proof-Labs/livingproof-results) defines the contract this adapter implements.
- [Verify Action](https://github.com/Living-Proof-Labs/verify-action) pushes newly filed runs after verification.
- [Report Action](https://github.com/Living-Proof-Labs/report-action) pulls runs into a folder before assembly.
- [Living Proof](https://github.com/Living-Proof-Labs/livingproof) is the coordinator. It discovers this package's command through the `livingproof.capability.commands` Python entry point ([plugin docs](https://github.com/Living-Proof-Labs/livingproof/blob/main/docs/plugins.md)). It runs the steps in order, and it refuses contract versions that don't match. This package never imports the umbrella CLI. CI workflows call the same commands.

The Actions stay thin wrappers that call this package's tested code. Ports to GitLab or CircleCI need only a new wrapper, or a new adapter for a different store.

### Push and pull with artifacts

```mermaid
sequenceDiagram
    participant F as Results folder
    participant G as This adapter
    participant A as GitHub artifacts
    Note over F,A: Verify Action pushes
    G->>F: read new runs
    G->>A: upload runs whose id is not stored yet
    Note over F,A: Report Action or a user pulls
    G->>A: list and download the selected runs
    G->>F: write runs/id.json and rebuild index.json
```

## Design decisions

These were agreed in discussion on 2026-12-07. They are the intended design. Not all of it is built yet.

- **The results folder is the interface.** It is also the default store, and it uses only the filesystem: `runs/<id>.json`, plus an `index.json` derived from the runs. The index can be rebuilt at any time, so it is never the source of truth.
- **Each run has a UUIDv7 id.** UUIDv7 ids are ordered by time, so runs sort without a lookup. A run file says what ran and its provenance, but never where it is stored. The results tool turns the id into a location.
- **Adapters push and pull.** Every non-filesystem store is an adapter with two jobs: push a folder's new runs up, and pull runs back down into the same folder layout. Both are keyed by id, so repeating either is safe.
- **The viewer is static.** The viewer and the evaluator views are static files in the Living Proof image. An assembly step puts them and the results folder into one directory. The CLI serves that directory over HTTP for local viewing, because a browser can't fetch JSON over `file://`. The report Action publishes the same directory to Pages. There is no server-side code.
- **Verify and report are separate.** Verify is read-only, and report deploys Pages. Workflows never request `pull-requests: write`, and results never go into PR comments.
- **CI wrappers stay thin.** CI integrations only call tested package code, because they will be rewritten for GitLab, CircleCI and others. Contracts ship as versioned packages with JSON Schemas. The `livingproof` coordinator refuses mismatched contract versions. `>=` floors state true minimums, and only `uv.lock` moves.
