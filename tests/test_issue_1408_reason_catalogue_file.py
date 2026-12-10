"""The committed Reason Catalogue (issue #1408) stays a valid catalogue.

The operator edits the catalogue by hand, so this checks only that the file
still loads; its reasons and wording are not rules.
"""

from __future__ import annotations

from pathlib import Path

from autoscout import reason_catalogue

REPO_ROOT = Path(__file__).resolve().parents[1]


def test_committed_reason_catalogue_loads() -> None:
    catalogue = reason_catalogue.load_catalogue(REPO_ROOT / reason_catalogue.DEFAULT_CATALOGUE, [])

    assert catalogue.reasons
