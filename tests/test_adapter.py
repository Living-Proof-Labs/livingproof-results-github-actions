# SPDX-License-Identifier: Apache-2.0
import zipfile
from io import BytesIO

import pytest

from livingproof_results_github_actions import adapter


def test_parse_run_ref():
    assert adapter.parse_run_ref("Living-Proof-Labs/demo#123") == (
        "Living-Proof-Labs",
        "demo",
        "123",
    )
    assert adapter.parse_run_ref("Living-Proof-Labs/demo/artifacts/456") == (
        "Living-Proof-Labs",
        "demo",
        "456",
    )


@pytest.mark.parametrize("bad_ref", ["", "demo#1", "owner/repo", "owner/repo#0"])
def test_rejects_invalid_run_ref(bad_ref):
    with pytest.raises(ValueError, match="Invalid RUN_REF"):
        adapter.parse_run_ref(bad_ref)


def test_rejects_path_traversal_in_zip(tmp_path):
    buf = BytesIO()
    with zipfile.ZipFile(buf, "w") as archive:
        archive.writestr("../escape.json", "{}")
    with pytest.raises(ValueError, match="Unsafe archive entry path"):
        adapter.materialize_results_zip(buf.getvalue(), tmp_path)
