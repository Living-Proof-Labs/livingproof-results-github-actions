# SPDX-License-Identifier: Apache-2.0
import hashlib
import importlib.util
import json
from pathlib import Path

import pytest

SPEC = importlib.util.spec_from_file_location(
    "pypi_handoff", Path(__file__).resolve().parents[1] / "tools" / "pypi_handoff.py"
)
assert SPEC is not None and SPEC.loader is not None
handoff = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(handoff)


def test_eligible_tags():
    assert not handoff.eligible("v1.0.1")
    assert handoff.eligible("v1.0.2")
    assert not handoff.eligible("v1.1.0-rc.1")


def test_stage_verifies_checksums_and_digests(tmp_path):
    downloads = tmp_path / "downloads"
    downloads.mkdir()
    wheel = downloads / "livingproof_results_github_actions-1.0.2-py3-none-any.whl"
    sdist = downloads / "livingproof_results_github_actions-1.0.2.tar.gz"
    wheel.write_bytes(b"wheel-bytes")
    sdist.write_bytes(b"sdist-bytes")
    w_sha = hashlib.sha256(b"wheel-bytes").hexdigest()
    s_sha = hashlib.sha256(b"sdist-bytes").hexdigest()
    (downloads / "SHA256SUMS").write_text(
        f"{w_sha}  {wheel.name}\n{s_sha}  {sdist.name}\n", encoding="utf-8"
    )
    release_json = tmp_path / "release.json"
    release_json.write_text(
        json.dumps(
            {
                "html_url": "https://github.com/Living-Proof-Labs/livingproof-results-github-actions/releases/tag/v1.0.2",
                "draft": False,
                "prerelease": False,
                "assets": [
                    {"name": wheel.name, "state": "uploaded", "digest": f"sha256:{w_sha}"},
                    {"name": sdist.name, "state": "uploaded", "digest": f"sha256:{s_sha}"},
                ],
            }
        ),
        encoding="utf-8",
    )
    out = tmp_path / "staged"
    checksums = handoff.stage(release_json, downloads, out, "v1.0.2", "a" * 40)
    assert f"{w_sha}  {wheel.name}\n" in checksums
    assert (out / wheel.name).read_bytes() == b"wheel-bytes"


def test_stage_rejects_mismatch(tmp_path):
    downloads = tmp_path / "downloads"
    downloads.mkdir()
    wheel = downloads / "livingproof_results_github_actions-1.0.2-py3-none-any.whl"
    sdist = downloads / "livingproof_results_github_actions-1.0.2.tar.gz"
    wheel.write_bytes(b"wheel-bytes")
    sdist.write_bytes(b"sdist-bytes")
    (downloads / "SHA256SUMS").write_text(f"{'0' * 64}  {wheel.name}\n", encoding="utf-8")
    release_json = tmp_path / "release.json"
    release_json.write_text(
        json.dumps(
            {
                "html_url": "https://github.com/Living-Proof-Labs/livingproof-results-github-actions/releases/tag/v1.0.2",
                "draft": False,
                "prerelease": False,
                "assets": [],
            }
        ),
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="Checksum mismatch"):
        handoff.stage(release_json, downloads, tmp_path / "staged", "v1.0.2", "a" * 40)
