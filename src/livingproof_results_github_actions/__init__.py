# SPDX-License-Identifier: Apache-2.0
"""GitHub Actions artifact store adapter for Living Proof Labs results."""

from importlib.metadata import PackageNotFoundError, version

try:
    __version__ = version("livingproof-results-github-actions")
except PackageNotFoundError:
    __version__ = "0.1.dev0"
