# Agent instructions

<!-- renovate: guidelines -->
[collaboration-guidelines v10.0.26](https://github.com/Living-Proof-Labs/collaboration-guidelines/blob/v10.0.26/AGENTS.md)
applies, with its procedures, to every change in this repository.

Local additions:
- This repository provides the `livingproof-results-github-actions`
  distribution and its `results-github-actions` entry point under
  `livingproof.commands`.
- Do not depend on the `livingproof` umbrella CLI.
- Retrieve explicitly selected GitHub Actions artifacts with caller-supplied
  credentials (never log tokens) and materialize the standard Results folder.
- Original repository content is Apache-2.0.
- Use `task setup` and `task verify`.
- Substantive changes stay in a draft pull request until independent review.
- Do not enable new registry/security permissions or alter organization settings.
