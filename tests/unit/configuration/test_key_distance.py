"""Thresholds for unit-cost edits to config key strings (Unicode code points)."""

import pytest

from stochastic_warfare.simulation.scenario_config import _is_within_edit_distance


@pytest.mark.parametrize(
    ("left", "right", "distance"),
    [
        ("", "", 0),
        ("ledger", "ledger", 0),
        ("", "shelf", 5),  # length difference alone determines the distance
        ("book", "brook", 1),
        ("catalog", "katalog", 1),
        ("café", "cafe\u0301", 2),  # replace é with e, then insert combining accent
        ("abab", "baba", 2),  # delete first letter and append it; not four substitutions
        ("kitten", "sitting", 3),
        ("aaaaaaaa", "bbbbbbbb", 8),
    ],
)
def test_key_distance_includes_exact_threshold(left: str, right: str, distance: int) -> None:
    for limit in range(distance + 2):
        assert _is_within_edit_distance(left, right, maximum=limit) is (distance <= limit)
        assert _is_within_edit_distance(right, left, maximum=limit) is (distance <= limit)
