"""Regression tests for the strict balance determination.

The original implementation declared a batch balanced whenever the summed
absolute deviation stayed under a flat 1e-5 per-group tolerance.  A single
household capped at the 2x upper bound could therefore be reported as
"balanced" against a target of 2.000005 (real shortfall 5e-6 per group) and
downstream could collect weights that never hit the targets.
"""

import math

import numpy as np

from app.weighting import (
    BALANCE_ABS_EPS,
    GAP_TOLERANCE,
    UPPER_FACTOR,
    solve,
)


def _res(households, targets):
    return solve(households, [(t[0], t[1], t[2]) for t in targets])


def test_single_household_target_above_upper_bound_is_unbalanced():
    households = [
        {"household_id": "H1", "district": "D1", "size_band": "S1",
         "init_weight": 1.0},
    ]
    targets = [
        ("district", "D1", 2.000005),
        ("size_band", "S1", 2.000005),
    ]
    res = _res(households, targets)
    assert res.failure_reason is None
    assert res.balanced is False
    # Best feasible solution sits at the 2x upper bound.
    assert abs(res.weights[0] - UPPER_FACTOR) < 1e-7
    # Both dimensions miss by the same 5e-6 shortfall.
    for diff in res.group_diffs:
        assert diff["target_count"] == 2.000005
        assert abs(diff["weighted_count"] - 2.0) < 1e-7
        assert abs(diff["difference"] - (-5e-6)) < 1e-7
    assert res.gap > 1e-6


def test_exactly_reachable_six_decimal_target_is_balanced():
    households = [
        {"household_id": "H1", "district": "D1", "size_band": "S1",
         "init_weight": 1.0},
    ]
    targets = [
        ("district", "D1", 2.0),
        ("size_band", "S1", 2.0),
    ]
    res = _res(households, targets)
    assert res.failure_reason is None
    assert res.balanced is True
    assert abs(res.weights[0] - 2.0) < 1e-7
    assert all(abs(d["difference"]) < 1e-7 for d in res.group_diffs)


def test_every_group_must_match_not_just_total_gap():
    # Two groups miss by 5e-6 each: total gap 1e-5 used to pass the old
    # flat-tolerance check; per-group strictness must now reject it.
    households = [
        {"household_id": "H1", "district": "D1", "size_band": "S1",
         "init_weight": 1.0},
        {"household_id": "H2", "district": "D2", "size_band": "S2",
         "init_weight": 1.0},
    ]
    targets = [
        ("district", "D1", 2.000005),
        ("district", "D2", 2.000005),
        ("size_band", "S1", 2.000005),
        ("size_band", "S2", 2.000005),
    ]
    res = _res(households, targets)
    assert res.balanced is False
    assert all(abs(d["difference"]) > 4e-6 for d in res.group_diffs)


def test_balance_band_stays_below_input_granularity():
    # The smallest meaningful input deviation is 1e-6; the noise band must
    # remain several times smaller, and the stage-2 freeze slack even tighter.
    assert BALANCE_ABS_EPS < 5e-7
    assert GAP_TOLERANCE < 1e-7


def test_million_scale_real_shortfall_is_detected():
    households = [
        {"household_id": "H1", "district": "D1", "size_band": "S1",
         "init_weight": 500_000.0},
    ]
    targets = [
        ("district", "D1", 1_000_000.000001),
        ("size_band", "S1", 1_000_000.000001),
    ]
    res = _res(households, targets)
    assert res.balanced is False
    # The stage-1 slacks expose the real 1e-6 shortfall even though the
    # stage-2 weight itself carries ~5e-9 floating-point noise.
    assert all(abs(d["difference"]) > 1e-7 for d in res.group_diffs)


def test_million_scale_exact_target_is_balanced():
    households = [
        {"household_id": "H1", "district": "D1", "size_band": "S1",
         "init_weight": 500_000.0},
    ]
    targets = [
        ("district", "D1", 1_000_000.0),
        ("size_band", "S1", 1_000_000.0),
    ]
    res = _res(households, targets)
    assert res.balanced is True
    # Stage-1 balance is exact; served weights stay within the factor box.
    assert all(
        abs(w - 1_000_000.0) <= 1e-6 for w in res.weights
    )


def test_tiny_weights_six_decimal_granularity_is_respected():
    # At the smallest six-decimal inputs the decision is governed by the
    # scale-free stage-1 slack band: an exact target balances, while a
    # one-unit-of-the-sixth-decimal shortfall on the *weight* (5e-7 here,
    # the lower detection bound) is reported as unbalanced.
    households = [
        {"household_id": "H1", "district": "D1", "size_band": "S1",
         "init_weight": 0.000001},
    ]
    exact = _res(
        households,
        [("district", "D1", 0.000002), ("size_band", "S1", 0.000002)],
    )
    assert exact.balanced is True

    short = _res(
        households,
        [("district", "D1", 0.0000025), ("size_band", "S1", 0.0000025)],
    )
    assert short.balanced is False
    assert all(abs(d["difference"]) > 4e-7 for d in short.group_diffs)


def test_large_batch_strict_per_group_decision():
    rng = np.random.default_rng(7)
    n, m = 3000, 30
    households = [
        {
            "household_id": f"H{i}",
            "district": f"D{i % m}",
            "size_band": f"S{i % (m // 2)}",
            "init_weight": round(float(rng.uniform(1e-6, 100.0)), 6),
        }
        for i in range(n)
    ]
    targets = []
    for dimension, column in (("district", "district"),
                              ("size_band", "size_band")):
        grouped: dict[str, float] = {}
        for hh in households:
            grouped[hh[column]] = grouped.get(hh[column], 0.0) + hh["init_weight"]
        targets.extend(
            (dimension, group, round(total, 6))
            for group, total in sorted(grouped.items())
        )

    balanced = _res(households, targets)
    assert balanced.failure_reason is None
    assert balanced.balanced is True

    # 3x the initial weighted totals exceeds the 2x upper factor for every
    # group: the strict per-group rule must reject the whole batch even
    # though the summed gap is large in absolute terms.
    impossible = [(d, g, value * 3.0) for d, g, value in targets]
    unbalanced = _res(households, impossible)
    assert unbalanced.balanced is False
    assert all(
        abs(d["difference"]) > BALANCE_ABS_EPS
        for d in unbalanced.group_diffs
    )
    for hh, weight in zip(households, unbalanced.weights):
        assert (
            0.5 * hh["init_weight"] - 1e-9
            <= weight
            <= 2.0 * hh["init_weight"] + 1e-9
        )


def test_reported_differences_reconcile_with_weights():
    households = [
        {"household_id": "H1", "district": "D1", "size_band": "S1",
         "init_weight": 10.0},
        {"household_id": "H2", "district": "D1", "size_band": "S2",
         "init_weight": 3.0},
    ]
    targets = [
        ("district", "D1", 1000.0),
        ("size_band", "S1", 1000.0),
        ("size_band", "S2", 5.0),
    ]
    res = _res(households, targets)
    assert res.balanced is False
    # Differences are aggregated from the actual per-household weights.
    for diff in res.group_diffs:
        members = [
            w for hh, w in zip(households, res.weights)
            if hh[diff["dimension"]] == diff["group_name"]
        ]
        weighted = math.fsum(members)
        assert abs(weighted - diff["weighted_count"]) < 1e-12
        assert abs((weighted - diff["target_count"]) - diff["difference"]) < 1e-12
    # Weights remain inside the 0.5x..2x factor box.
    for hh, w in zip(households, res.weights):
        assert 0.5 * hh["init_weight"] - 1e-9 <= w <= 2.0 * hh["init_weight"] + 1e-9
