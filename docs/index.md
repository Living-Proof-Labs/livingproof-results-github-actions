# GitHub Actions results storage

Stores and retrieves Living Proof verification results as GitHub Actions artifacts.

## Scope

Stage canonical `runs/<id>/` folders into GitHub Actions artifacts, list workflow
and repository artifacts, load selected artifacts back into the standard
Results layout, prepare capped default-branch histories with optional
higher-revision overlay (`prepare-history`), and export verified run folders
from the current execution as non-blocking JUnit XML (`export-junit`).

## First useful action

List or load saved default-branch workflow runs (add `--include-pull-requests`
for pull request runs, `--include-workflow-dispatch` for same-repository
`workflow_dispatch` runs on non-default branches, or target
`owner/repo#artifact_id` directly) with `GH_TOKEN` or `GITHUB_TOKEN` exported:

```sh
livingproof-results-github-actions list owner/repo --workflow verify.yml --prefix livingproof-results- --json
livingproof-results-github-actions load owner/repo --workflow verify.yml --prefix livingproof-results- --output results
livingproof-results-github-actions load owner/repo --workflow verify.yml --prefix livingproof-results- --include-pull-requests --output results
livingproof-results-github-actions load owner/repo --workflow scenarios.yml --prefix livingproof-results- --include-workflow-dispatch --output results
livingproof-results-github-actions prepare-history --repo owner/repo --output history --json
livingproof-results-github-actions export-junit --results-dir results --out artifacts/scenarios.xml --json
```

Every command is documented on [Commands](../commands.md), the adapter contract
is on [Contracts](../contracts.md), and the Python module signatures are on
[API](../api.md).

- [Documentation home](https://docs.livingprooflabs.com/)
- [Repository overview](../README.md)
- [History preview](history-preview.md)
- [Contribute](contribute.md)
- [Help](../help.md)
