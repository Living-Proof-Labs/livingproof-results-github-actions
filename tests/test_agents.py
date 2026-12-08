# SPDX-License-Identifier: Apache-2.0
"""Check AGENTS.md collaboration-guidelines pin consistency."""

import re
from pathlib import Path

_AGENTS = Path(__file__).resolve().parents[1] / "AGENTS.md"
_RENOVATE_GUIDELINES = re.compile(
    r"<!--\s*renovate:\s*guidelines\s*-->\s*\n"
    r"\[collaboration-guidelines\s+(v[0-9]+\.[0-9]+\.[0-9]+)\]"
    r"\((https://github\.com/Living-Proof-Labs/collaboration-guidelines/blob/"
    r"(v[0-9]+\.[0-9]+\.[0-9]+)/AGENTS\.md)\)"
)
_GUIDELINES_URL = re.compile(
    r"https://github\.com/Living-Proof-Labs/collaboration-guidelines/(?:blob|tree)/"
    r"(v[0-9]+\.[0-9]+\.[0-9]+)/[^\s)]+"
)


def test_agents_guidelines_pin_is_consistent():
    text = _AGENTS.read_text(encoding="utf-8")
    matches = list(_RENOVATE_GUIDELINES.finditer(text))
    assert len(matches) == 1, f"expected 1 Renovate guidelines link, found {len(matches)}"
    label_version, _url, url_version = matches[0].groups()
    assert label_version == url_version, (
        f"AGENTS.md label version {label_version!r} != URL version {url_version!r}"
    )

    all_versions = _GUIDELINES_URL.findall(text)
    assert all_versions, "expected at least one collaboration-guidelines URL in AGENTS.md"
    mismatched = [version for version in all_versions if version != label_version]
    assert not mismatched, (
        f"AGENTS.md guidelines URLs use mismatched versions {mismatched} (expected {label_version})"
    )
